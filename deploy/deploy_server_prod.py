#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全发布 server/server.py 到生产 Docker 宿主机（先对比、留备份、验语法、重启验收）。

绝不硬编码任何服务器密码；连接信息统一通过参数或环境变量注入：
    SSH_HOST          生产机 IP/域名（必填，或通过 --host 传入）
    SSH_PORT          SSH 端口（默认 22）
    SSH_USER          SSH 用户名（默认 root）
    MINRIGS_SSH_PASS  SSH 密码（未设置时自动尝试本机 SSH 密钥）

用法：
    # 1. 只读对比线上实时 /opt/minrigs/server.py 与本地 server/server.py（不改线上）
    python deploy/deploy_server_prod.py --host <IP> --diff

    # 2. 执行发布：生成 build_info.json -> 备份线上 -> 原子上传 -> 语法校验 -> 重启容器 -> 线上验收
    python deploy/deploy_server_prod.py --host <IP> --apply
"""
import argparse
import difflib
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL_SERVER = os.path.join(ROOT, "server", "server.py")
LOCAL_BUILD_INFO = os.path.join(ROOT, "server", "data", "build_info.json")
LOCAL_SSH_CFG = os.path.join(ROOT, "deploy", "ssh_config.json")
STAMP_SCRIPT = os.path.join(ROOT, "tools", "stamp_build.py")


def load_local_ssh_cfg():
    """读取被 gitignore 忽略的本地 deploy/ssh_config.json（仅作缺省兜底）。"""
    if not os.path.isfile(LOCAL_SSH_CFG):
        return {}
    try:
        with open(LOCAL_SSH_CFG, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def connect_ssh(host, port, user, password):
    import paramiko

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = dict(hostname=host, port=port, username=user, timeout=20)
    if password:
        kwargs.update(password=password, look_for_keys=False, allow_agent=False)
    cli.connect(**kwargs)
    return cli


def ssh_run(cli, cmd, timeout=60):
    _i, o, e = cli.exec_command(cmd, timeout=timeout)
    out = o.read().decode("utf-8", "replace")
    err = e.read().decode("utf-8", "replace")
    rc = o.channel.recv_exit_status()
    return rc, out, err


def fetch_remote_text(sftp, path):
    with sftp.open(path, "rb") as f:
        return f.read().decode("utf-8", "replace")


def cmd_diff(cli, remote_dir):
    sftp = cli.open_sftp()
    try:
        remote_py = fetch_remote_text(sftp, remote_dir.rstrip("/") + "/server.py")
    finally:
        sftp.close()
    local_py = open(LOCAL_SERVER, encoding="utf-8").read()
    diff = list(difflib.unified_diff(
        remote_py.splitlines(),
        local_py.splitlines(),
        fromfile="PROD:" + remote_dir.rstrip("/") + "/server.py",
        tofile="LOCAL:server/server.py",
        n=2,
    ))
    added = sum(1 for l in diff if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in diff if l.startswith("-") and not l.startswith("---"))
    print(f"=== 实时对比：{len(remote_py.splitlines())} 行 (线上) vs {len(local_py.splitlines())} 行 (本地) ===")
    print(f"差异统计：+{added} / -{removed} 行\n")
    if not diff:
        print("线上与本地完全一致。")
    else:
        print("\n".join(diff[:300]))
        if len(diff) > 300:
            print(f"... 其余 {len(diff) - 300} 行已折叠")
    rc, out, _ = ssh_run(cli, f"docker ps --filter name=minrigs --format '{{{{.Names}}}} | {{{{.Status}}}}'")
    print("\n=== 线上容器状态 ===")
    print(out.strip() or "(未查到 minrigs 容器)")


def cmd_apply(cli, remote_dir, public_url, allow_dirty=False):
    # 1. 生成 build_info.json
    r = subprocess.run([sys.executable, STAMP_SCRIPT], cwd=ROOT, capture_output=True, text=True)
    print("=== 1. 生成 build_info.json ===")
    print(r.stdout.strip())
    if r.returncode != 0:
        raise RuntimeError("stamp_build.py 失败: " + r.stderr)
    info = json.loads(open(LOCAL_BUILD_INFO, encoding="utf-8").read())
    if info.get("dirty") and not allow_dirty:
        raise RuntimeError("工作区存在未提交改动，已中止发布（如需强制发布请加 --allow-dirty）")

    ts = time.strftime("%Y%m%d_%H%M%S")
    rdir = remote_dir.rstrip("/")
    bak_path = f"{rdir}/server.py.bak.{ts}"
    tmp_path = f"{rdir}/server.py.new.{ts}"

    print(f"\n=== 2. 备份并原子上传到 {rdir} ===")
    rc, out, err = ssh_run(cli, f"cp -a {rdir}/server.py {bak_path}")
    if rc != 0:
        raise RuntimeError(f"备份失败: {err}")
    print(f"已备份线上原件 -> {bak_path}")

    sftp = cli.open_sftp()
    try:
        sftp.put(LOCAL_SERVER, tmp_path)
        sftp.put(LOCAL_BUILD_INFO, f"{rdir}/data/build_info.json.tmp")
    finally:
        sftp.close()

    # 3. 校验新文件语法，通过后原子替换
    rc, out, err = ssh_run(
        cli,
        f"python3 -m py_compile {tmp_path} 2>/dev/null || "
        f"docker exec minrigs python -m py_compile /app/server.py && "
        f"chmod 644 {tmp_path} && mv -f {tmp_path} {rdir}/server.py && "
        f"mv -f {rdir}/data/build_info.json.tmp {rdir}/data/build_info.json",
    )
    if rc != 0:
        ssh_run(cli, f"rm -f {tmp_path} {rdir}/data/build_info.json.tmp")
        raise RuntimeError(f"替换或语法校验失败: {err}")

    rc, out, err = ssh_run(cli, "docker exec minrigs python -m py_compile /app/server.py")
    if rc != 0:
        ssh_run(cli, f"cp -a {bak_path} {rdir}/server.py")
        raise RuntimeError(f"容器内语法校验失败，已自动回滚原件: {err}")

    print("=== 3. 重启 minrigs 容器 ===")
    rc, out, err = ssh_run(cli, "docker restart minrigs")
    if rc != 0:
        raise RuntimeError(f"容器重启失败: {err}\n回滚命令: cp -a {bak_path} {rdir}/server.py && docker restart minrigs")

    time.sleep(3)
    print("=== 4. 线上接口验收 ===")
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for ep in ("/api/health", "/api/price", "/api/signed_manifest"):
        url = public_url.rstrip("/") + ep
        with op.open(url, timeout=12) as resp:
            body = resp.read().decode("utf-8", "replace")
            print(f"  GET {ep:20s} -> {resp.status} | {body[:180]}")

    rc, logs, _ = ssh_run(cli, "docker logs --tail 15 minrigs")
    print("\n=== 5. 容器启动日志（最近 15 行）===")
    print(logs.strip())
    print(f"\n发布完成！如需回滚可执行：\n  cp -a {bak_path} {rdir}/server.py && docker restart minrigs")


def main():
    local_cfg = load_local_ssh_cfg()
    ap = argparse.ArgumentParser(description="安全发布 server/server.py 到生产机")
    ap.add_argument("--host", default=os.environ.get("SSH_HOST") or local_cfg.get("host", ""), help="生产机 IP/域名")
    ap.add_argument("--port", type=int, default=int(os.environ.get("SSH_PORT") or local_cfg.get("port") or 22))
    ap.add_argument("--user", default=os.environ.get("SSH_USER") or local_cfg.get("user") or "root")
    ap.add_argument("--remote-dir", default="/opt/minrigs")
    ap.add_argument("--public-url", default="https://bapimine.click")
    ap.add_argument("--diff", action="store_true", help="只读对比线上实时 server.py（默认）")
    ap.add_argument("--apply", action="store_true", help="执行备份、上传、重启与验收")
    ap.add_argument("--allow-dirty", action="store_true", help="允许工作区未提交时发布")
    args = ap.parse_args()

    if not args.host:
        print("错误：请通过 --host、环境变量 SSH_HOST 或本地 deploy/ssh_config.json 指定生产机地址。")
        return 2
    pw = os.environ.get("MINRIGS_SSH_PASS") or os.environ.get("SSH_PASS") or local_cfg.get("password") or ""
    cli = connect_ssh(args.host, args.port, args.user, pw)
    try:
        if args.apply:
            cmd_apply(cli, args.remote_dir, args.public_url, allow_dirty=args.allow_dirty)
        else:
            cmd_diff(cli, args.remote_dir)
    finally:
        cli.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
