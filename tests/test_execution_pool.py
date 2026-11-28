from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace

import pytest

from dra.execution import ExecutionConfig, ExecutionError, ExecutionSession


def pool_type():
    from dra.execution_pool import ExecutionPool
    return ExecutionPool


def fake_session(root, run, conversation=None):
    s=ExecutionSession(root/run,run,ExecutionConfig(enabled=True),conversation_id=conversation)
    s.client=SimpleNamespace(close=lambda:None)
    s.container=SimpleNamespace(id=run,attrs={'State':{'Running':True}},reload=lambda:None,
                                remove=lambda **kwargs:None)
    s.image_id='image';s.container_name=run
    return s


def test_pool_exclusive_lease_and_idle_reuse(tmp_path):
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True),start_checker=False)
    one=fake_session(tmp_path,'r1')
    two=fake_session(tmp_path,'r2','r1')
    assert pool.acquire(one) is None
    with pytest.raises(ExecutionError,match='workspace_busy'): pool.acquire(two)
    assert pool.park(one)
    assert pool.acquire(two).container.id=='r1'
    assert not pool.park(one)  # 旧轮不能释放新轮的租用。
    pool.forget(two)


def test_idle_expiry_only_reaps_idle_entries_and_capacity_evicts_oldest(tmp_path):
    cfg=ExecutionConfig(enabled=True,idle_timeout_s=10,max_containers=2)
    pool=pool_type()(tmp_path,cfg,start_checker=False)
    active=fake_session(tmp_path,'active'); warm=fake_session(tmp_path,'warm')
    removed=[]
    warm.container.remove=lambda **kw:removed.append('warm')
    pool.acquire(active);pool.acquire(warm);pool.park(warm)
    third=fake_session(tmp_path,'third')
    pool.acquire(third)
    assert removed==['warm'] and pool.active[active.workspace.key] is active
    pool.park(third)
    pool.reap(now=time.monotonic()+11)
    assert not pool.warm and pool.active[active.workspace.key] is active
    pool.forget(active)


def test_cleanup_failure_quarantines_and_retry_clears(tmp_path,monkeypatch):
    from dra import execution
    import docker
    pending=set();monkeypatch.setattr(execution,'_PENDING',pending)
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True,idle_timeout_s=1),start_checker=False)
    one=fake_session(tmp_path,'r1')
    pool.acquire(one);pool.park(one)
    def fail(**kw): raise docker.errors.DockerException('offline')
    one.container.remove=fail
    with pytest.raises(ExecutionError,match='cleanup_pending'):
        pool.reap(now=time.monotonic()+2)
    assert pending=={'r1'} and pool.warm
    one.container.remove=lambda **kw:None
    pool.reap(now=time.monotonic()+2)
    assert not pending and not pool.warm


def test_control_helper_failure_is_not_a_healthy_idle_container(tmp_path):
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True),start_checker=False)
    one=fake_session(tmp_path,'r1');one.pool=pool;one.state='ready'
    pool.acquire(one)
    one._exec=lambda *args,**kwargs:{'ok':True,'stdout':'{"ok":false,"error_code":"file_error"}'}
    one.release()
    assert one.state=='closed' and not pool.warm and not pool.active


def test_lease_helper_failure_is_not_success(tmp_path):
    one=fake_session(tmp_path,'r1')
    one._exec=lambda *args,**kwargs:{'ok':True,'stdout':'{"ok":false,"error_code":"path_denied"}'}
    with pytest.raises(ExecutionError,match='lease_failed'): one._renew_lease(600)


def test_shutdown_can_clean_idle_and_unlocked_sessions_while_one_is_stuck(tmp_path):
    pool = pool_type()(tmp_path, ExecutionConfig(enabled=True), start_checker=False)
    blocked = fake_session(tmp_path, "blocked")
    running = fake_session(tmp_path, "running")
    idle = fake_session(tmp_path, "idle")
    removed = []
    for session in (blocked, running, idle):
        session.pool = pool
        session.container.remove = lambda *, run_id=session.run_id, **_: removed.append(run_id)
        pool.acquire(session)
    pool.park(idle)
    entered, release = threading.Event(), threading.Event()

    def hold():
        with blocked.lock:
            entered.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as threads:
        holding = threads.submit(hold)
        try:
            assert entered.wait(2)
            threads.submit(pool.shutdown, wait_for_active=False).result(timeout=2)
            assert set(removed) == {"idle", "running"}
        finally:
            release.set()
        holding.result()


@pytest.mark.parametrize('first,second', [('bridge', 'none'), ('none', 'bridge')])
def test_network_policy_change_destroys_warm_container(tmp_path, first, second):
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True),start_checker=False)
    one=fake_session(tmp_path,'r1')
    one.config=one.config.model_copy(update={'network_mode':first})
    two=fake_session(tmp_path,'r2','r1')
    two.config=two.config.model_copy(update={'network_mode':second})
    removed=[]
    one.container.remove=lambda **kw:removed.append('r1')
    pool.acquire(one);pool.park(one)
    assert pool.acquire(two) is None
    assert removed==['r1'] and not pool.warm
    pool.forget(two)


@pytest.mark.docker
def test_periodic_idle_checker_reclaims_without_another_request(tmp_path):
    import docker
    cfg=ExecutionConfig(enabled=True,idle_timeout_s=.2,idle_check_s=.1)
    pool=pool_type()(tmp_path,cfg)
    one=ExecutionSession(tmp_path/'r1','r1',cfg,pool=pool)
    try:
        one.tool('write_file',{'path':'/workspace/work/persist','content':'saved'})
        container=one.container;one.release()
        until=time.monotonic()+3
        while pool.warm and time.monotonic()<until: time.sleep(.05)
        assert not pool.warm
        with pytest.raises(docker.errors.NotFound): container.reload()
        assert (one.workspace.path/'work'/'persist').read_text()=='saved'
    finally: pool.shutdown()


@pytest.mark.docker
def test_real_warm_reuse_resets_inputs_budgets_and_logs(tmp_path):
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True),start_checker=False)
    one=ExecutionSession(tmp_path/'r1','r1',pool.config,pool=pool)
    two=ExecutionSession(tmp_path/'r2','r2',pool.config,pool=pool,conversation_id='r1')
    try:
        one.import_file('first.json',b'old input')
        assert one.tool('bash',{'command':'echo first > /workspace/work/data.txt'})['ok']
        cid=one.container.id
        one.release()
        assert one.state=='released' and pool.warm
        assert two.tool('read_file',{'path':'/workspace/work/data.txt'})['content']=='first\n'
        assert two.container.id==cid and two.reused
        assert two.commands==0 and not two.inputs and two.input_bytes==0
        assert not two.tool('read_file',{'path':'/workspace/input/first.json'})['ok']
        one.close()  # 旧对象不得销毁已由新轮接管的容器。
        assert two.tool('bash',{'command':'echo second'})['ok']
        assert two.commands==1
        assert one.directory!=two.directory
    finally:
        pool.shutdown()


@pytest.mark.docker
def test_idle_destroy_and_new_controller_recover_files(tmp_path):
    cfg=ExecutionConfig(enabled=True,idle_timeout_s=1)
    pool=pool_type()(tmp_path,cfg,start_checker=False)
    one=ExecutionSession(tmp_path/'r1','r1',cfg,pool=pool)
    try:
        one.tool('write_file',{'path':'/workspace/work/data','content':'saved'})
        cid=one.container.id;one.release()
        pool.reap(now=time.monotonic()+2)
        assert not pool.warm
        pool.shutdown()
        replacement=pool_type()(tmp_path,cfg,start_checker=False)
        try:
            two=ExecutionSession(tmp_path/'r2','r2',cfg,pool=replacement,conversation_id='r1')
            assert two.tool('read_file',{'path':'/workspace/work/data'})['content']=='saved'
            assert two.container.id!=cid
        finally: replacement.shutdown()
    finally: pool.shutdown()


@pytest.mark.docker
def test_background_process_is_not_parked_and_cancel_keeps_files(tmp_path):
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True),start_checker=False)
    one=ExecutionSession(tmp_path/'r1','r1',pool.config,pool=pool)
    try:
        assert one.tool('bash',{'command':'echo saved > /workspace/work/a; sleep 100 >/dev/null 2>&1 &'})['ok']
        one.release()
        assert one.state=='closed' and not pool.warm and not pool.active
        assert (one.workspace.path/'work'/'a').read_text()=='saved\n'
    finally: pool.shutdown()


@pytest.mark.docker
def test_warm_container_gets_a_new_lease_beyond_first_run_deadline(tmp_path):
    import docker
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True),start_checker=False)
    one=ExecutionSession(tmp_path/'r1','r1',pool.config,pool=pool)
    try:
        # 冷启动、安全检查和依赖清单不占用本测试的短租期。
        receipt=one.tool('bash',{'command':'echo ok'})
        assert receipt['ok'], (receipt,one.summary())
        assert one.state=='ready', one.summary()
        original=one.container
        # 容器就绪后才设置研究截止时间，并实际缩短容器租期。
        one.deadline=time.monotonic()+10
        one._renew_lease(one._lease_ttl())
        expires_before_release=one.lease_until
        one.release()
        diagnostic={'session':one.summary(),'previous_lease_until':expires_before_release,
                    'now':time.monotonic(),'warm_keys':list(pool.warm)}
        assert one.state=='released', diagnostic
        assert one.workspace.key in pool.warm, diagnostic
        assert pool.warm[one.workspace.key].container.id==original.id, diagnostic
        assert time.monotonic()<expires_before_release, diagnostic
        # 等到续租前的容器租期确实已过；只延长研究 deadline 不能让测试通过。
        time.sleep(max(0,expires_before_release-time.monotonic())+.3)
        try:
            original.reload()
        except docker.errors.NotFound:
            pytest.fail(f'待用容器在原租期后消失：{diagnostic}')
        assert original.attrs['State']['Running'], (diagnostic,original.attrs['State'])
    finally: pool.shutdown()


@pytest.mark.docker
def test_cancelled_pooled_command_keeps_lease_until_run_release(tmp_path):
    import threading
    flag=threading.Event()
    pool=pool_type()(tmp_path,ExecutionConfig(enabled=True),start_checker=False)
    one=ExecutionSession(tmp_path/'r1','r1',pool.config,pool=pool,cancelled=flag.is_set)
    two=ExecutionSession(tmp_path/'r2','r2',pool.config,pool=pool,conversation_id='r1')
    try:
        one.tool('write_file',{'path':'/workspace/work/data','content':'saved'})
        timer=threading.Timer(.2,flag.set);timer.start()
        try:
            with pytest.raises(ExecutionError,match='cancelled'):
                one.tool('bash',{'command':'sleep 100','timeout_s':10})
        finally: timer.cancel()
        assert one.state=='ready' and pool.active[one.workspace.key] is one
        flag.clear()
        assert one.tool('bash',{'command':'echo resumed'})['ok']
        one.release()
        assert not pool.active and pool.warm
        assert two.tool('read_file',{'path':'/workspace/work/data'})['content']=='saved'
    finally: pool.shutdown()
