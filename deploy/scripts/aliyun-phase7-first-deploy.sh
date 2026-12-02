#!/bin/bash
# SuperNova Aliyun staging. Run from the host administrator's terminal.
set -eu
umask 077
exec /usr/bin/python3 -I - <<'PY'
import fcntl
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

APP = Path("/opt/supernova-staging")
INCOMING = Path("/var/lib/supernova-deploy/incoming")
OLD_SHA = "ba0bd4241b6ed0ccd31afee068ce47db91146b2d"
NEW_SHA = "7c041599974f8a29cb2ae89090bea81728b06262"
# SHA-256 of the installed Phase 6 files and their reviewed Phase 7 replacements.
FILES = {
    "compose.staging.yaml": ("f09f9a3fde6b9ce052de9dad7f2c2df20ab537422a7100c1927bc579edfab1f2", "c8d2fe50fa58387b3ad0306450334bf7e45805cc99c7761f1b3ec37f8cfad250"),
    "deploy-staging.sh": ("c016fb449dc69059f1e4f1bb9a7197d9de861cebf8ff523d6a601c95de1ce609", "a155fc540df22f2bb23f610fdf9a7eeaff41fe96bf8ce65b26119bd74317f166"),
    "rollback-staging.sh": ("3783152a0405543deccb46ec036296b35543b30c1ae798eed08280516027acd6", "0dc05a5aff392807ab138115609d758ecec69747a7942936031d8c33d165cc8d"),
    "accept-phase7.py": (None, "767f1fccd819db743c38aaa029d790e38026f44ca2c09f2992f7b8eaed580875"),
}
# CI run 46821831605, deploy job 143260011703. Values are in CLI argument order.
DIGESTS = (
    "sha256:9f3abbb94a360f4c4a4aa47c87b182934df4eb0fe2a26e0b57f6c5b2f0528d24",
    "sha256:addc558b29c334008c2f8b8a8850f4b0aa1571aaed41dadf8fb857d4b270b528",
    "sha256:f2c55c89b347e4f456bf7cddabe1e583ceb4ae713222d1e3f5463c8035266a85",
)


def say(message):
    print("[Phase7] " + message, flush=True)


def check(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def trusted(path, kind):
    s = path.lstat()
    check(kind(s.st_mode) and s.st_uid == 0 and not s.st_mode & 0o022,
          f"请核对主机可信路径的类型、属主和写权限：{path}")


def snapshot(path):
    # Open the file once, then install only the bytes that were hashed.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        s = os.fstat(source.fileno())
        check(stat.S_ISREG(s.st_mode) and 0 < s.st_size <= 128 * 1024,
              f"不是预期的常规发布文件：{path}")
        data = source.read(128 * 1024 + 1)
        check(len(data) == s.st_size, f"读取期间文件发生变化：{path}")
        return data


def compatible_acceptance(record):
    # Reproduce the reviewed e64f644 release of the standalone runner offline.
    original = snapshot(APP / "accept-phase7.py")
    check(hashlib.sha256(original).hexdigest() == FILES["accept-phase7.py"][1],
          "已安装验收脚本的指纹与 #50 不符。")
    old = b"    result = subprocess.run(args, check=False, input=stdin, text=True, capture_output=True, timeout=120)\n"
    replacement = b"""    # The Aliyun host runs this script with its system Python 3.6.8.
    result = subprocess.run(
        args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", timeout=120,
    )
"""
    check(original.count(old) == 1, "验收脚本与预期版本不符。")
    compatible = original.replace(old, replacement)
    check(hashlib.sha256(compatible).hexdigest() ==
          "b71ece708ed508b5a69b33fc26dfc89898b929d9a3415dd335fbad8b9d8aa3df",
          "兼容版验收脚本指纹校验失败。")
    runner = record / "accept.py"
    runner.write_bytes(compatible)
    return runner


def run():
    check(os.geteuid() == 0, "请在阿里云主机的管理员终端运行。")
    trusted(APP.parent, stat.S_ISDIR)
    trusted(APP, stat.S_ISDIR)
    trusted(APP / ".env", stat.S_ISREG)
    # Both the incoming files and the host release are validated before installation.
    lock = APP / ".deploy-staging.lock"
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "wb") as handle:
        trusted(lock, stat.S_ISREG)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = APP / ".last_successful_tag"
        trusted(marker, stat.S_ISREG)
        deployed = marker.read_text().strip()
        check(deployed in (OLD_SHA, NEW_SHA), f"当前成功版本不在本次升级范围：{deployed}")
        for directory in (APP / "backups", APP / "releases"):
            if os.path.lexists(directory):
                trusted(directory, stat.S_ISDIR)
        release = APP / "releases" / f"{NEW_SHA}.env"
        if os.path.lexists(release):
            trusted(release, stat.S_ISREG)
            expected = "".join(f"SUPERNOVA_{s}_IMAGE=macbook201808/supernova@{d}\n"
                               for s, d in zip(("API", "CONSOLE", "ASTRBOT_RUNTIME"), DIGESTS))
            check(snapshot(release) == expected.encode(), "现存同 SHA 镜像清单与本次 CI 不符。")
        current = APP / ".current-images.env"
        current_target = None
        if os.path.lexists(current):
            check(current.is_symlink() and current.lstat().st_uid == 0, "保留现有 .current-images.env，请核对其类型和属主。")
            current_target = APP / os.readlink(str(current))
            check(current_target in (release, APP / "releases" / f"{OLD_SHA}.env"),
                  "保留现有 .current-images.env，请核对其指向的版本。")
            trusted(current_target, stat.S_ISREG)
        already_deployed = deployed == NEW_SHA
        if already_deployed:
            check(current_target == release, "已部署 #50，但当前镜像清单与记录不一致，请核对主机。")
        changes = {}
        for name, (old_hash, new_hash) in FILES.items():
            path = APP / name
            previous = None
            if os.path.lexists(path):
                trusted(path, stat.S_ISREG)
                previous = snapshot(path)
            current = hashlib.sha256(previous).hexdigest() if previous is not None else None
            if current == new_hash:
                if name.endswith(".sh") and not path.stat().st_mode & stat.S_IXUSR:
                    changes[name] = (previous, previous)
                continue
            check(current == old_hash, f"保留现场文件 {name}，其内容不匹配已知部署版本。")
            new = snapshot(INCOMING / name)
            check(hashlib.sha256(new).hexdigest() == new_hash, f"上传区发布文件指纹不符：{name}")
            changes[name] = (previous, new)
        (APP / "backups").mkdir(mode=0o700, exist_ok=True)
        record = Path(tempfile.mkdtemp(prefix="phase7-handoff-", dir=APP / "backups"))
        say(f"主机成功版本 {deployed[:12]}；发布记录目录 {record}")
        with tempfile.TemporaryDirectory(prefix=".phase7-files-", dir=APP) as scratch:
            for name, (previous, new) in changes.items():
                if previous is not None:
                    original = record / name
                    original.write_bytes(previous)
                    original.chmod(stat.S_IMODE((APP / name).stat().st_mode))
                staged = Path(scratch) / name
                staged.write_bytes(new)
                staged.chmod(0o700 if name.endswith(".sh") else 0o600)
            for name in changes:
                os.replace(Path(scratch) / name, APP / name)
        runner = compatible_acceptance(record)
    # The official deployment and acceptance scripts each take the same lock.
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
           "HOME": "/root", "LANG": "C.UTF-8"}
    if not already_deployed:
        say("正在按三份 CI 镜像摘要部署，现有流程会先备份数据库，再迁移和检查服务。")
        with (record / "deploy.log").open("wb") as log:
            result = subprocess.run([str(APP / "deploy-staging.sh"), NEW_SHA, *DIGESTS],
                                    cwd=APP, env=env, stdout=log, stderr=subprocess.STDOUT)
        check(result.returncode == 0, f"部署退出 {result.returncode}，请在主机查看 {record}/deploy.log")
    say("开始双租户 API 实测。验收会重启 Runtime Manager 并清理本轮测试机器人。")
    receipt = record / "acceptance.jsonl"
    say(f"脱敏验收输出同时写入 {receipt}")
    with receipt.open("wb") as log, (record / "acceptance.stderr").open("wb") as errors:
        with subprocess.Popen(["/usr/bin/python3", "-I", str(runner), NEW_SHA],
                              cwd=APP, env=env, stdout=subprocess.PIPE, stderr=errors) as process:
            for line in process.stdout:
                log.write(line)
                log.flush()
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            code = process.wait()
    (record / "acceptance.exit").write_text(f"{code}\n")
    if code in (0, 3):
        say("平台模型与 BYOK 均通过。" if code == 0 else
            "两个租户的平台模型均通过；主机未配置专用 BYOK，本项未测。")
        say("本次从主机验证 API；浏览器控制台操作需另行验收。")
    else:
        say(f"主机验收失败（返回 {code}）。脱敏验收输出见 {receipt}。")
    return code if code in (0, 3) else 1


try:
    sys.exit(run())
except BlockingIOError:
    say("部署锁正在使用。请等现有发布或验收完成。")
    sys.exit(1)
except (OSError, RuntimeError, ValueError) as exc:
    say(str(exc))
    sys.exit(1)
PY
