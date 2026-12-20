"""行为化收集（P1）：原脚本式顶层断言包入 test 函数，断言不变。"""


def test_test_backup_probe2493_script_assertions():
    # v2.4.93 备份目的地保存后连通性监测回归（源码断言，NAS 无 pytest 时可直接跑）
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    w = (root/'backend/app/worker.py').read_text()
    r = (root/'backend/app/api/v1/routes.py').read_text()
    h = (root/'backend/app/static/index.html').read_text()
    assert 'def probe_backup_destination' in w
    assert 'PROPFIND' in w and '.vl-probe.txt' in w
    assert '账号或密码不对' in w and '目录不存在' in w and 'SSL 证书错误' in w
    assert 'ex.submit(probe_backup_destination, dict(d))' in r and '连通正常：' in r and '连通失败：' in r
    assert 'probe_results' in r
    assert '保存并监测连通性' in h and '有目的地不通' in h
    print('ok')
