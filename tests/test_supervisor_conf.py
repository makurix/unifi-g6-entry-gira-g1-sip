"""docker/supervisord.conf must parse with supervisor's own parser and name the right programs."""
import os

from supervisor.options import ServerOptions

HERE = os.path.dirname(os.path.abspath(__file__))


def test_supervisord_conf_parses(tmp_path, monkeypatch):
    src = open(os.path.join(HERE, "..", "docker", "supervisord.conf")).read()
    # paths and the service user only exist inside the container
    src = (src.replace("/run/supervisor", str(tmp_path)).replace("/run/gira/logs", str(tmp_path))
              .replace("user=bridge", "user=root").replace("chown=root:bridge", "chown=root:root")
              .replace("/dev/fd/1", str(tmp_path / "out")))
    conf = tmp_path / "supervisord.conf"
    conf.write_text(src)
    monkeypatch.setenv("WEB_PORT", "5000")
    opts = ServerOptions()
    opts.configfile = str(conf)
    opts.process_config(do_usage=False)
    programs = {pc.name: pc for group in opts.process_group_configs for pc in group.process_configs}
    assert {"ffmpeg_loopback", "baresip_g1", "baresip_g2", "bridge"} <= set(programs)
    assert "uvicorn bridge:app" in programs["bridge"].command
    # the log files live on the 24 MB RAM disk (compose.yaml): they must stay small
    for name in ("ffmpeg_loopback", "baresip_g1", "baresip_g2", "bridge"):
        pc = programs[name]
        assert pc.stdout_logfile.startswith(str(tmp_path))
        assert pc.stdout_logfile_maxbytes * (pc.stdout_logfile_backups + 1) <= 4 * 1024 * 1024
    # no program may give up for good after a few failed starts
    for name in ("ffmpeg_loopback", "baresip_g1", "baresip_g2", "bridge"):
        assert programs[name].startretries == 1000, name
    # a hanging baresip ignores SIGTERM: do not wait long before SIGKILL
    assert programs["baresip_g1"].stopwaitsecs == 5 and programs["baresip_g2"].stopwaitsecs == 5
