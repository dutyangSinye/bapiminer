# -*- coding: utf-8 -*-
"""
扒皮矿工·矿机端 · 三步开挖客户端（Windows GUI）

对标 Vminer 的使用方式：选内核 -> 填钱包/选矿池 -> 开始挖。
内置：矿工进程守护（崩溃自动拉起）、GPU 监控（nvidia-smi）、
      群控上报（填中控地址即接入 minrigs 看板）、收益预估、开机自启。

命令行:
    python miner_client.py              启动 GUI
    python miner_client.py --selftest   无 GUI 自检（配置组装/解析/上报）
打包: pyinstaller --onefile --noconsole --name BaPiMiner miner_client.py
"""

import atexit
import ctypes
import ctypes.wintypes as _wt
import hashlib
import io
import json
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import urllib.parse

BASE = os.path.dirname(os.path.abspath(__file__)) if not getattr(sys, "frozen", False) \
    else os.path.dirname(sys.executable)
CONFIG_FILE = os.path.join(BASE, "client_config.json")
LOG_FILE = os.path.join(BASE, "client.log")
# 单实例之间「把界面叫回来」的信号文件：第二个实例写它，正在跑的实例轮询到就开窗口。
# 为什么需要它：用户点 X 关掉窗口后，托盘图标在 Win11 上可能被折叠进「隐藏的图标」，
# 于是双击 exe 成了唯一能回到界面的入口 —— 老逻辑只会弹「已在运行」的模态框。
SHOW_SIGNAL = os.path.join(BASE, ".show_window")


def machine_fingerprint():
    """本机指纹（16 hex）。用来识别「这份配置是从别的机器复制过来的」。

    Windows 上用 HKLM\\SOFTWARE\\Microsoft\\Cryptography\\MachineGuid —— 装机时生成、
    重装系统才变，正是我们要的粒度；拿不到就退回主机名。
    """
    parts = [socket.gethostname().lower()]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Cryptography") as k:
            guid, _ = winreg.QueryValueEx(k, "MachineGuid")
        parts.append(str(guid))
    except Exception:  # noqa: BLE001
        parts.append(os.environ.get("COMPUTERNAME", ""))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def ensure_machine_identity(cfg):
    """配置若来自另一台机器，就地重置成本机身份；返回 True 表示做了重置。

    为什么必须重置：中控按「机器名 + 接入码」认机器。复制安装会把别人的
    机器名和接入码一起带过来，于是这台机器要么顶替别人的身份上报（两台机器
    互相打架），要么在删了重下之后与本机旧条目对不上、永远 401。
    """
    fp = machine_fingerprint()
    copied = bool(cfg.get("machine_id")) and str(cfg["machine_id"]) != fp
    if copied:
        cfg["token"] = ""
        cfg["rig_name"] = socket.gethostname().lower()[:20]
        cfg["display_name"] = ""
        cfg["rig_bound"] = False
        cfg["user_id"] = 0
        cfg["username"] = ""
        cfg["user_token"] = ""
    cfg["machine_id"] = fp
    return copied


_heal_state = {"n": 0, "ts": 0.0}


def heal_rig_identity(cfg, gap=20.0):
    """401 自愈（模块级，内核下载/上报都能用）：换接入码；名字被占则加短后缀。

    返回 (新机器名, 新接入码)。中控按「名字 + 接入码」认机器，令牌不匹配直接 401；
    把客户端目录复制到别的机器、重装系统、换目录都会造成这种不一致。
    """
    now = time.time()
    if now - _heal_state["ts"] < gap:          # 冷却：一次故障别连环改名
        return (str(cfg.get("rig_name") or socket.gethostname().lower()),
                str(cfg.get("token") or ""))
    tries = _heal_state["n"]
    _heal_state["ts"] = now
    _heal_state["n"] = tries + 1
    old_name = str(cfg.get("rig_name") or socket.gethostname().lower())[:20]
    name = old_name if tries == 0 else ("%s-%s" % (old_name[:15], os.urandom(2).hex()))
    token = "rig-" + os.urandom(8).hex()
    cfg["rig_name"] = name
    cfg["token"] = token
    if not cfg.get("display_name") or cfg.get("display_name") == old_name:
        cfg["display_name"] = name
    save_config(cfg)
    log_write("401 自愈：重新注册身份 %s（第 %d 次）" % (name, tries + 1))
    return name, token


def save_config(cfg):
    """原子写配置（先写 .tmp 再替换），失败只返回 False。"""
    try:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
        return True
    except OSError:
        return False

# 发版时与 BaPiMiner.spec 的 version 一起改：中控端也用 data/client_release.json 里的同值
CLIENT_VERSION = "1.13.0.27"
EXE_PATH = sys.executable if getattr(sys, "frozen", False) else ""

# ---------------------------------------------------------------- 升级链路信任根
# 矿机端只接受「用下面这把公钥验签通过」的升级清单，不信任中控返回的任何字段：
# 文件字节和它的 sha256 如果来自同一个未鉴权响应，那只防传输损坏、不防替换。
#
# 私钥在发布机上离线保管（keys/publisher_ed25519.key，已 gitignore）：
#   python tools/sign_manifest.py keygen   -> 生成
#   python tools/sign_manifest.py pubkey   -> 打印公钥填到这里
#
# ⚠ 换公钥 = 所有旧矿机从此再也升不动（只能手动重装），务必想清楚再动。
PUBLISHER_PUBKEY = "b14fc60ce8beb1977ae7b31aca1937b075b55a72977d00bec74ad7b3310952d7"

MANIFEST_SCHEMA = 1
MANIFEST_PATH = "/api/signed_manifest"


def _manifest_canonical(manifest):
    """签名覆盖的字节；必须与 tools/sign_manifest.py::canonical 完全一致。"""
    payload = {k: v for k, v in manifest.items() if k != "sig"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _ver_tuple(version):
    """'1.13.0.1' -> (1, 13, 0, 1)；非数字段按 0。"""
    out = []
    for seg in str(version or "").split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out) or (0,)


def _ver_gt(a, b):
    """版本 a 是否严格高于 b（按段比较，缺位补 0）。"""
    ta, tb = _ver_tuple(a), _ver_tuple(b)
    width = max(len(ta), len(tb))
    ta = ta + (0,) * (width - len(ta))
    tb = tb + (0,) * (width - len(tb))
    return ta > tb


# ---- Ed25519 验签（纯标准库）----
# 与 tools/ed25519.py 同源，这里只保留验签所需部分；两边一致性由
# tests/test_signing.py 用 RFC 8032 向量交叉校验（改一边不改另一边会立刻挂测试）。
_ED_P = 2 ** 255 - 19
_ED_L = 2 ** 252 + 27742317777372353535851937790883648493
_ED_D = -121665 * pow(121666, _ED_P - 2, _ED_P) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)


def _ed_recover_x(y):
    if y >= _ED_P:
        raise ValueError("y 非规范编码")
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P) % _ED_P
    x = pow(xx, (_ED_P + 3) // 8, _ED_P)
    if (x * x - xx) % _ED_P != 0:
        x = x * _ED_I % _ED_P
    return _ED_P - x if x & 1 else x


def _ed_on_curve(point):
    x, y = point
    xx, yy = x * x % _ED_P, y * y % _ED_P
    return (-xx + yy - 1 - _ED_D * xx * yy) % _ED_P == 0


def _ed_decode(data):
    if len(data) != 32:
        raise ValueError("点编码长度错误")
    v = int.from_bytes(data, "little")
    y = v & ((1 << 255) - 1)
    x = _ed_recover_x(y)
    if (x & 1) != (v >> 255) & 1:
        x = _ED_P - x
    if not _ed_on_curve((x, y)):
        raise ValueError("点不在曲线上")
    return (x, y)


def _ed_add(p1, p2):
    x1, y1 = p1
    x2, y2 = p2
    common = _ED_D * x1 * x2 * y1 * y2 % _ED_P
    x3 = (x1 * y2 + x2 * y1) * pow(1 + common, _ED_P - 2, _ED_P) % _ED_P
    y3 = (y1 * y2 + x1 * x2) * pow(1 - common, _ED_P - 2, _ED_P) % _ED_P
    return (x3 % _ED_P, y3 % _ED_P)


def _ed_mul(point, scalar):
    result = (0, 1)
    while scalar:
        if scalar & 1:
            result = _ed_add(result, point)
        point = _ed_add(point, point)
        scalar >>= 1
    return result


def _ed_base():
    y = 4 * pow(5, _ED_P - 2, _ED_P) % _ED_P
    return (_ed_recover_x(y), y)


_ED_B = _ed_base()


def ed25519_verify(message, signature, pk):
    """验签：任何非法输入都返回 False，不抛异常。"""
    try:
        if len(signature) != 64 or len(pk) != 32:
            return False
        big_r = _ed_decode(signature[:32])
        a = _ed_decode(pk)
        s = int.from_bytes(signature[32:], "little")
        if s >= _ED_L:                       # 防签名延展
            return False
        h = int.from_bytes(hashlib.sha512(signature[:32] + pk + message).digest(),
                           "little") % _ED_L
        return _ed_mul(_ED_B, s) == _ed_add(big_r, _ed_mul(a, h))
    except Exception:  # noqa: BLE001
        return False


def parse_signed_manifest(raw):
    """解析并验签升级清单。返回 (manifest, 错误原因)；失败时 manifest 为 None。"""
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8-sig")     # 容忍 Windows 工具加的 BOM
        manifest = json.loads(raw)
    except (TypeError, ValueError) as e:
        return None, "清单不是合法 JSON：%s" % e
    if not isinstance(manifest, dict):
        return None, "清单结构异常"
    if manifest.get("schema") != MANIFEST_SCHEMA:
        return None, "清单版本不支持（%r）" % manifest.get("schema")
    if not isinstance(manifest.get("client"), dict):
        return None, "清单缺少 client 段"
    try:
        signature = bytes.fromhex(str(manifest.get("sig") or ""))
        pubkey = bytes.fromhex(PUBLISHER_PUBKEY)
    except ValueError:
        return None, "清单签名或内置公钥格式错误"
    if not ed25519_verify(_manifest_canonical(manifest), signature, pubkey):
        return None, "清单验签失败（内容被改过，或不是发布私钥签发）"
    return manifest, ""


# ---------------------------------------------------------------- 子进程静默启动
# 打包成 --noconsole 后本进程没有控制台，任何控制台子程序（nvidia-smi / taskkill /
# cmd.exe / 挖矿内核）只要没显式声明 CREATE_NO_WINDOW，Windows 都会给它配一个可见的
# CMD 窗口。统一走下面两个封装，别再直接调 subprocess。

CREATE_NO_WINDOW = 0x08000000          # 不分配控制台
DETACHED_PROCESS = 0x00000008          # ⚠ 不要用于跑 bat/脚本：cmd 无控制台时，
                                       # bat 里的外部命令（tasklist/find/timeout）会各弹一个可见窗口。
                                       # 脚本类一律用 CREATE_NO_WINDOW（隐藏控制台可继承）。
CREATE_NEW_PROCESS_GROUP = 0x00000200

_SI = {"ready": False, "obj": None}


def hidden_startupinfo():
    """STARTF_USESHOWWINDOW + SW_HIDE，兜底某些内核自己 AllocConsole 的情况。"""
    if os.name != "nt":
        return None
    if not _SI["ready"]:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        _SI["obj"] = si
        _SI["ready"] = True
    return _SI["obj"]


def run_hidden(cmd, timeout=10, check=False):
    """跑一条命令并取 stdout，全程不出现窗口。异常/超时返回空串（与原逻辑一致）。"""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, check=check,
                           startupinfo=hidden_startupinfo(),
                           creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
        return (r.stdout or b"").decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def popen_hidden(cmd, cwd=None, pipe_out=True, detached=False):
    """静默拉起子进程。pipe_out=True 时接管 stdout+stderr（便于读日志），detached 用于自更新脚本。"""
    flags = 0
    if os.name == "nt":
        flags = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP) if detached else CREATE_NO_WINDOW
    kw = {"cwd": cwd, "startupinfo": hidden_startupinfo(),
          "creationflags": flags, "close_fds": True}
    if pipe_out:
        kw["stdout"] = subprocess.PIPE
        kw["stderr"] = subprocess.STDOUT
    else:
        kw["stdout"] = subprocess.DEVNULL
        kw["stderr"] = subprocess.DEVNULL
        kw["stdin"] = subprocess.DEVNULL
    return subprocess.Popen(cmd, **kw)

# ---------------------------------------------------------------- 预置数据

KERNELS = {
    "SRBMiner-MULTI": {
        "exe": "SRBMiner-MULTI.exe",
        "api_port": 21550,
        "api_type": "srbminer",
        "download": "https://www.srbminer.com/download.html",
        "label": "SRBMiner-MULTI",
        "key": "srbminer",
        "dev_fee": "1%",
        "note": "多卡通用，Pearl 官方推荐内核",
    },
    "BzMiner": {
        "exe": "bzminer.exe",
        "api_port": 4014,
        "api_type": "bzminer",
        "download": "https://www.bzminer.com/",
        "label": "BzMiner",
        "key": "bzminer",
        "dev_fee": "2%",   # 官方 README 对 pearl 算法公示 2%
        "note": "低功耗优先，单卡省电；pearl 开发者费 2%（比 SRBMiner 高）",
    },
    "WildRig": {
        "exe": "wildrig.exe",
        "api_port": 17799,
        "api_type": "wildrig",
        "download": "https://github.com/andru-kun/wildrig-multi/releases",
        "label": "WildRig",
        "key": "wildrig",
        "dev_fee": "0%~2%",
        "note": "支持 AMD / NVIDIA / Intel；pearlhash 对 RTX 30/40/50 系持续优化"
                "（0.51.x），连 pearlhash.xyz 池 0 开发费，其他矿池 2%",
    },
}

# ---------------------------------------------------------------- 矿池与节点
# 节点 region 分级口径（本产品定义，UI 与筛选规则都以此为准）：
#   cn     中国大陆节点   —— 真·直连，零跨境
#   hmt    中国港澳台节点 —— 同属中国，无需代理，延迟通常 < 100ms
#   abroad 海外节点       —— 需走国际出口，延迟与掉线率明显更高
#
# geo 为实测 IP 归属（2026-10 核对），用来识破「域名写着 cn / us、落地却在别处」：
#   cn.pearl.k1pool.com   域名标「cn」，实际落香港 AWS（18.163.123.95）
#   us.pearl.k1pool.com   域名标「us」，实际落加拿大 OVH（51.161.15.41）
# 这两个坑不写清楚，机主会以为自己在连大陆节点。
REGION_CN, REGION_HMT, REGION_ABROAD = "cn", "hmt", "abroad"

POOL_BRANDS = [
    {
        "id": "kryptex", "name": "Kryptex", "fee": "PPS+ 3%",
        "note": "多币种平台，PRL 节点覆盖最广，支持 TLS（同主机 8048）；默认 PPS+（SOLO 1%）",
        "nodes": [
            {"label": "中国香港", "region": REGION_HMT, "geo": "香港 · 九龙",
             "host": "prl-hk.kryptex.network", "port": 7048},
            {"label": "新加坡", "region": REGION_ABROAD, "geo": "新加坡",
             "host": "prl-sg.kryptex.network", "port": 7048},
            {"label": "欧洲", "region": REGION_ABROAD, "geo": "德国 · 法尔肯施泰因",
             "host": "prl.kryptex.network", "port": 7048},
            {"label": "北美", "region": REGION_ABROAD, "geo": "美国 · 弗吉尼亚",
             "host": "prl-us.kryptex.network", "port": 7048},
            {"label": "俄罗斯", "region": REGION_ABROAD, "geo": "俄罗斯 · 莫斯科",
             "host": "prl-ru.kryptex.network", "port": 7048},
        ],
    },
    {
        "id": "pearlhash", "name": "PearlHash", "fee": "1%",
        "note": "Pearl 官方专用池；配 WildRig 内核 0 开发费。全球 Anycast 单入口自动就近，无大陆机房",
        "nodes": [
            {"label": "全球（Anycast）", "region": REGION_ABROAD, "geo": "AWS Global Accelerator · 实测 ~111ms",
             "host": "pool.pearlhash.xyz", "port": 9000},
        ],
    },
    {
        "id": "k1pool", "name": "K1Pool", "fee": "0%",
        "note": "PPLNS 零费率；「中国线路」实际落地香港，非大陆机房",
        "nodes": [
            {"label": "中国线路", "region": REGION_HMT, "geo": "香港 · AWS",
             "host": "cn.pearl.k1pool.com", "port": 3360},
            {"label": "欧洲", "region": REGION_ABROAD, "geo": "法国 · 格拉沃利讷",
             "host": "eu.pearl.k1pool.com", "port": 3360},
            {"label": "美国", "region": REGION_ABROAD, "geo": "加拿大 · 博阿努瓦",
             "host": "us.pearl.k1pool.com", "port": 3360},
            {"label": "欧洲 SOLO", "region": REGION_ABROAD, "geo": "法国 · 格拉沃利讷",
             "host": "eu.pearlsolo.k1pool.com", "port": 3362},
        ],
    },
    {
        "id": "f2pool", "name": "F2Pool 飞鱼", "fee": "1%",
        "note": "PPLNS；钱包位填 F2Pool 账户名而非 PRL 地址",
        "nodes": [
            {"label": "全球", "region": REGION_ABROAD, "geo": "美国 · 旧金山",
             "host": "pearl.f2pool.com", "port": 5500},
        ],
    },
    {
        "id": "herominers", "name": "HeroMiners", "fee": "1%",
        "note": "PPLNS，界面与统计做得细",
        "nodes": [
            {"label": "全球", "region": REGION_ABROAD, "geo": "美国 · 旧金山",
             "host": "pearl.herominers.com", "port": 1200},
        ],
    },
    {
        "id": "alphapool", "name": "AlphaPool", "fee": "1%",
        "note": "新加坡单节点，亚太线路",
        "nodes": [
            {"label": "新加坡", "region": REGION_ABROAD, "geo": "新加坡",
             "host": "sg1.alphapool.tech", "port": 5571},
        ],
    },
]

CUSTOM_POOL_ID = "custom"
CUSTOM_POOL = {"id": CUSTOM_POOL_ID, "name": "自定义矿池…", "fee": "—",
               "note": "手动填写 stratum 地址", "nodes": []}

TIER_HINT = {
    "cn": "该矿池有中国大陆节点，已只列直连节点",
    "hmt": "该矿池无大陆节点，已只列中国港澳台节点（无需代理，延迟最低）",
    "none": "该矿池无中国直连节点，以下列出全部节点供选择",
}
REGION_TAG = {REGION_CN: "大陆直连", REGION_HMT: "中国港澳台", REGION_ABROAD: "海外"}


def pool_brand(bid):
    if bid == CUSTOM_POOL_ID:
        return CUSTOM_POOL
    for b in POOL_BRANDS:
        if b["id"] == bid:
            return b
    return None


def node_url(n):
    return "stratum+tcp://%s:%d" % (n["host"], n["port"])


def pool_candidates(bid):
    """按「中国直连优先」筛节点。

    返回 (nodes, tier)：
      tier=cn     池内有大陆节点  -> 只给大陆节点
      tier=hmt    无大陆、有港澳台 -> 只给港澳台节点
      tier=none   都没有          -> 给全部节点（并标注无直连）
    """
    b = pool_brand(bid)
    if not b or not b["nodes"]:
        return [], "none"
    for tier in (REGION_CN, REGION_HMT):
        hit = [n for n in b["nodes"] if n["region"] == tier]
        if hit:
            return hit, tier
    return list(b["nodes"]), "none"


def brand_of_url(url):
    """从已保存的 pool_url 反查品牌，找不到就归到自定义。"""
    u = (url or "").strip()
    for b in POOL_BRANDS:
        for n in b["nodes"]:
            if node_url(n) == u:
                return b, n
    return None, None


def short_addr(a):
    """钱包地址缩略：中间省略，两端保留。"""
    a = (a or "").strip()
    return a if len(a) <= 22 else (a[:10] + "…" + a[-8:])


def pool_display(url):
    """给状态区用的一行可读文案，例如「Kryptex · 中国香港（香港 · 九龙）」。"""
    b, n = brand_of_url(url)
    if b and n:
        return "%s · %s" % (b["name"], n["label"])
    return (url or "未设置")


_POOL_URL_RE = re.compile(r"^stratum\+(tcp|ssl)://[A-Za-z0-9._\-]+:\d{1,5}$")


def valid_pool_url(u):
    """stratum 地址格式校验。"""
    u = (u or "").strip()
    if not _POOL_URL_RE.match(u):
        return False
    try:
        return 0 < int(u.rsplit(":", 1)[1]) <= 65535
    except ValueError:
        return False


def allowed_pool_urls():
    """内置官方矿池节点白名单（已关闭自定义矿池）。"""
    return frozenset(
        node_url(n).lower()
        for b in POOL_BRANDS
        for n in b["nodes"]
    )


def is_official_pool_url(u):
    """仅当地址严格命中内置官方矿池节点时返回 True。"""
    u = (u or "").strip().lower()
    return bool(u) and u in allowed_pool_urls()


def probe_node(host, port, timeout=3.5, tries=2):
    """TCP 握手测延迟，返回最小毫秒数；全失败返回 None（= 当前网络不可达）。"""
    best = None
    for _ in range(tries):
        s = socket.socket()
        s.settimeout(timeout)
        t0 = time.time()
        try:
            s.connect((host, port))
            ms = (time.time() - t0) * 1000.0
            if best is None or ms < best:
                best = ms
        except OSError:
            pass
        finally:
            s.close()
    return None if best is None else int(round(best))


def node_display(n, ms=None):
    """节点下拉的显示文本：名称 + 落地 + 延迟。"""
    bits = [n["label"], n["geo"]]
    if ms is None:
        bits.append("未测速")
    elif ms is False:
        bits.append("不可达")
    else:
        bits.append("%dms" % ms)
    return " · ".join(bits)


# 测速结果缓存 {节点 url: 毫秒 | False(不可达)}，主页与设置页共用，避免重复测。
_NODE_MS = {}

ALGOS = {"PRL (Pearl)": "pearlhash"}

# 游戏模式（网吧式自动让卡）：检测到游戏进程出现即暂停挖矿让出显卡，
# 游戏进程消失后自动恢复。预设常见游戏进程名（小写），可在界面补充自定义。
GAME_PROCESSES = {
    "dota2.exe": "刀塔2",
    "tslgame.exe": "绝地求生",
    "pubglite-win64-shipping.exe": "绝地求生低配版",
    "cs2.exe": "CS2",
    "valorant-win64-shipping.exe": "无畏契约",
    "valorant.exe": "无畏契约",
    "r5apex.exe": "Apex英雄",
    "r5apex_dx12.exe": "Apex英雄",
    "overwatch.exe": "守望先锋",
    "league of legends.exe": "英雄联盟",
    "crossfire.exe": "穿越火线",
    "yuanshen.exe": "原神",
    "genshinimpact.exe": "原神国际服",
    "narakabladepoint.exe": "永劫无间",
    "escapefromtarkov.exe": "逃离塔科夫",
    "deltaforceclient-win64-shipping.exe": "三角洲行动",
    "deltaforceclient.exe": "三角洲行动",
    "deltaforce.exe": "三角洲行动",
    "cod.exe": "使命召唤",
    "naraka.exe": "永劫无间(旧)",
    "b1-win64-shipping.exe": "黑神话：悟空",
    "marvel-win64-shipping.exe": "漫威争锋",
    "starrail.exe": "崩坏：星穹铁道",
    "zenlesszonezero.exe": "绝区零",
}



def _default_kernel_dir():
    """内核目录默认跟着程序走，不可写时退回 %LOCALAPPDATA%\\BaPiMiner\\kernels。"""
    p = os.path.join(BASE, "kernels")
    try:
        os.makedirs(p, exist_ok=True)
        probe = os.path.join(p, ".w")
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
        return p
    except OSError:
        alt = os.path.join(os.environ.get("LOCALAPPDATA") or BASE, "BaPiMiner", "kernels")
        try:
            os.makedirs(alt, exist_ok=True)
        except OSError:
            pass
        return alt




def _default_pool_url():
    """默认矿池：按「中国直连优先」筛出的第一个节点。

    pool_candidates 的口径与 UI 里「自动挑节点」完全一致，
    保证首次启动的默认值就是推荐值。
    """
    try:
        for brand in POOL_BRANDS:
            nodes, _tier = pool_candidates(brand["id"])
            if nodes:
                return node_url(nodes[0])
    except Exception:  # noqa: BLE001
        pass
    return "stratum+tcp://prl-hk.kryptex.network:7048"


SERVER_PRIMARY = "https://bapimine.click"            # 标准 HTTPS 443（默认，兼容代理与全链路加密）
SERVER_HTTP_FALLBACK = "http://bapimine.click:8099"  # 直连 HTTP 8099 兼容回退
SERVER_LEGACY = os.environ.get("BAPIMINER_SERVER_FALLBACK", "").strip()
                      # 可选回退入口：通过环境变量注入，仓库里不写死任何备选域名
LEGACY_HTTP_SERVERS = (
    "http://bapimine.click:8099",
    "http://www.bapimine.click:8099",
    "http://43.159.169.178:8099",
    "http://bapimine.click",
    "http://www.bapimine.click",
)


def migrate_server_to_https(cfg, timeout=3.0):
    """将旧版明文 HTTP/8099 中控地址自动平滑迁移至 HTTPS 443。

    先探测 https://bapimine.click/api/health 确认本机网络/证书可用：
    · 可用 → 更新 cfg["server"] 并落盘保存，返回 True
    · 不可用 → 保留原地址避免矿机失联，返回 False
    """
    cur = str(cfg.get("server") or "").strip().rstrip("/").lower()
    if cur not in LEGACY_HTTP_SERVERS:
        return False
    try:
        resp = http_json(SERVER_PRIMARY.rstrip("/") + "/api/health", timeout=timeout)
        if not isinstance(resp, dict) or not resp.get("ok"):
            return False
    except Exception:  # noqa: BLE001
        return False
    cfg["server"] = SERVER_PRIMARY
    save_config(cfg)
    return True


def pick_default_server(timeout=2.5):
    """首次启动时挑一个能连上的中控。

    优先探测标准 HTTPS 443（全链路加密且兼容各类代理），不可达时依次回退
    HTTP 8099 与可选环境变量入口。
    """
    for url in (SERVER_PRIMARY, SERVER_HTTP_FALLBACK, SERVER_LEGACY):
        if not url:
            continue
        try:
            http_json(url.rstrip("/") + "/api/health", timeout=timeout)
            return url
        except Exception:  # noqa: BLE001
            continue
    return SERVER_PRIMARY


DEFAULT_CFG = {
    "kernel": "SRBMiner-MULTI",
    "kernel_dir": _default_kernel_dir(),
    "algo": "PRL (Pearl)",
    "pool_url": _default_pool_url(),
    "wallet": "",
    "worker": socket.gethostname().lower()[:20],
    "autostart": False,
    "autorestart": True,
    "gamemode": True,      # 游戏模式：检测到游戏进程自动暂停挖矿
    "games": [],           # 额外自定义游戏进程名（小写 exe 名，如 mygame.exe）
    "ignore_miners": [],   # 已确认忽略的「其他挖矿程序」进程名
    "check_other_miners": True,   # 检测本机其他挖矿程序并提示关闭
    "server": SERVER_PRIMARY,  # 中控地址已内置，留空不上报
    "token": "",           # 中控接入口令（留空则自动生成随机口令）
    "rig_name": socket.gethostname().lower(),
    # 中控显示名称（可改；rig_name 是机器身份不可改）
    "display_name": "",
    # 中控账号登录态（1.13.0.0 多用户）
    "user_token": "",     # 中控下发的会话 token
    "username": "",       # 当前登录的中控账号
    "user_id": 0,         # 当前登录账号 id（0 = 未登录）
    "is_admin": False,    # 当前登录账号是否管理员
    "rig_bound": False,   # 本机是否已绑定到当前账号
}

UNIT_THS = {"H": 1e-12, "K": 1e-9, "M": 1e-6, "G": 1e-3, "T": 1.0, "": 1e-12}
def kernel_dir_for(kernel_key, kernel_dir):
    """每个内核一个独立子目录：<kernel_dir>/<内核名>/。

    为什么必须分开：不同内核的 exe 不能混在同一个目录里。
    WildRig 之类的内核带加壳自校验，启动时会检查「自己所在目录」的内容，
    发现混进了别的内核的文件（PearlMiner.exe / SRBMiner-MULTI.exe /
    各自的 ReadMe、license、bat 脚本）就判定为「文件被篡改/已损坏」，
    直接弹 "File corrupted! This program has been manipulated..." 并拒绝运行。
    分目录后各内核互不干扰。
    """
    if not kernel_dir:
        return ""
    k = KERNELS.get(kernel_key) or {}
    sub = k.get("dir") or kernel_key or "kernel"
    # 内核名里可能出现路径分隔符等，做一次安全清洗
    sub = "".join(ch for ch in str(sub) if ch.isalnum() or ch in "-_.")
    if not sub:
        sub = "kernel"
    return os.path.join(kernel_dir, sub)


def shutil_move(src, dst):
    """移动文件（跨盘时退化为复制+删除）。"""
    import shutil
    if os.path.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))
    if os.path.exists(dst):
        try:
            os.remove(dst)
        except OSError:
            return
    try:
        os.replace(src, dst)
    except OSError:
        try:
            shutil.copy2(src, dst)
            os.remove(src)
        except OSError:
            pass


# 每个内核官方包自带的「附属文件」——它们必须跟自己的 exe 待在同一目录，
# 否则加壳自校验会认为文件被篡改。解压时整体搬进内核专属子目录。
# 旧布局里各内核的「标志文件」——用来把平铺的文件归类到各内核。
# 依据是实测文件清单：WildRig 官方包带 start-BitCore-*.bat / help.txt /
# license.txt / print-devices.bat；SRB 带 WinRing0x64.sys / list-*.bat；
# Bz 带 bzminer.worker.log / env-vars.txt；Pearl 带 PearlMiner.exe / _internal。
KERNEL_FILE_OWNERS = (
    ("WildRig", (
        "wildrig.exe", "help.txt", "license.txt", "print-devices.bat",
        "print-help.bat", "start-BitCore*.bat", "start-Nexa.bat",
        "start-Evrmore.bat", "start-Meowcoin.bat", "start-Zano.bat",
        "start-Phicoin.bat", "start-Pearl.bat", "start-Kyla.bat",
        "start-Quartus.bat", "start-GpuMiner*.bat", "start-randomx.bat",
        "start-Qubitcoin-*.bat", "start-Radiant*.bat", "start-Raptoreum.bat",
        "start-Ravencoin.bat", "start-Sero.bat", "start-SkyDoge.bat",
        "start-TelestAI.bat", "start-Neoxa.bat", "start-PEARL.bat",
        "Autotune", "Cache", "Help",
    )),
    ("SRBMiner-MULTI", (
        "SRBMiner-MULTI.exe", "WinRing0x64.sys", "guided-setup.bat",
        "list-algorithms.bat", "list-gpu-devices.bat", "help.bat",
        "start-mining-*.bat", "start_worker_*.bat", "start_proxy_*.bat",
        "THIRD_PARTY_NOTICES.txt",
    )),
    ("BzMiner", (
        "bzminer.exe", "bzminer.worker.log", "env-vars.txt", "config.txt",
    )),
)


def _kernel_file_belongs(filename, pats):
    """文件名是否属于该内核（大小写不敏感，支持 * 通配）。"""
    import fnmatch as _fn
    low = filename.lower()
    for pat in pats:
        if "*" in pat:
            if _fn.fnmatch(low, pat.lower()):
                return True
        elif low == pat.lower():
            return True
    return False


def _migrate_kernel_layout(root=None):
    """把「所有内核混在一个目录」的旧布局整理成「每内核一个子目录」。

    旧版客户端把 WildRig / SRBMiner / BzMiner 的文件平铺解压到同一个目录，
    而不同内核的 exe 不能混在一起——加壳内核会做目录完整性自校验，
    发现旁边有别的内核的文件就判定为「文件被篡改」而拒绝运行。

    必须「全树扫描」：实测旧布局里 wildrig.exe 会藏在
    kernels\\PearlMiner-SRB-0.1.2\\ 这种子目录里（当年客户端复用目录所致），
    只扫根目录会漏掉，弹窗依旧。

    规则：
      1) 递归定位每个内核的 exe 当前在哪个目录（排除已在正确子目录的）
      2) 把该目录里属于本内核的「文件」搬进内核专属子目录
      3) exe 本身最后搬
    只搬文件不搬目录，避免误伤目录结构。返回移动的文件数。
    """
    if os.name != "nt":
        return 0
    if not root:
        root = _default_kernel_dir()
    if not root or not os.path.isdir(root):
        return 0
    import glob as _glob
    moved = 0
    for key, pats in KERNEL_FILE_OWNERS:
        k = KERNELS.get(key) or {}
        exe_name = k.get("exe") or ""
        if not exe_name:
            continue
        dest = kernel_dir_for(key, root)
        if not dest:
            continue
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError:
            continue
        dest_abs = os.path.normcase(os.path.abspath(dest))
        # 1) 全树找这个内核的 exe（排除已经位于正确子目录的）
        src_exe = ""
        try:
            hits = _glob.glob(os.path.join(root, "**", exe_name), recursive=True)
        except Exception:  # noqa: BLE001
            hits = []
        for h in sorted(hits):
            if not os.path.isfile(h):
                continue
            if os.path.normcase(os.path.abspath(os.path.dirname(h))) == dest_abs:
                continue
            src_exe = h
            break
        if not src_exe:
            continue
        src_dir = os.path.dirname(src_exe)
        # 2) 把 src_dir 里属于本内核的文件搬进 dest
        try:
            names = sorted(os.listdir(src_dir))
        except OSError:
            names = []
        for fn in names:
            sp = os.path.join(src_dir, fn)
            if not os.path.isfile(sp):
                continue
            if not _kernel_file_belongs(fn, pats):
                continue
            dp = os.path.join(dest, fn)
            if os.path.exists(dp):
                continue
            try:
                shutil_move(sp, dp)
                moved += 1
            except Exception:  # noqa: BLE001
                pass
        # 3) exe 本身也搬（它在 pats 里时上面已搬；不在则单独搬）
        dp = os.path.join(dest, os.path.basename(src_exe))
        if not os.path.exists(dp):
            try:
                shutil_move(src_exe, dp)
                moved += 1
            except Exception:  # noqa: BLE001
                pass
    if moved:
        log_write("内核目录已整理为每内核独立子目录（移动 %d 个文件）" % moved)
    return moved
def _match_app_title(title):
    """判断一个窗口标题是不是矿机端 UI（Edge app 窗口）。

    标题来自 client/web/index.html 的 <title>，实际是「扒皮矿工·矿机端」。
    这里做「包含」而不是「完全相等」：标题里可能带额外后缀
    （Edge 有时会在后面追加计数或状态），完全相等会漏判。
    """
    if not title:
        return False
    t = title.strip()
    return ("矿机端" in t) and ("扒皮矿工" in t)


def user32_visible(hwnd):
    """窗口是否可见（可见但最小化也算）。"""
    u = ctypes.windll.user32
    u.IsWindowVisible.argtypes = [_wt.HWND]
    u.IsWindowVisible.restype = _wt.BOOL
    return bool(u.IsWindowVisible(hwnd))


def user32_textlen(hwnd):
    """窗口标题长度（0 表示无标题）。"""
    u = ctypes.windll.user32
    u.GetWindowTextLengthW.argtypes = [_wt.HWND]
    u.GetWindowTextLengthW.restype = ctypes.c_int
    return int(u.GetWindowTextLengthW(hwnd))


def user32_text(hwnd, n):
    """取窗口标题文本。"""
    u = ctypes.windll.user32
    u.GetWindowTextW.argtypes = [_wt.HWND, _wt.LPWSTR, ctypes.c_int]
    u.GetWindowTextW.restype = ctypes.c_int
    buf = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _iter_top_windows():
    """遍历所有顶层窗口 hwnd（不用 EnumWindows 回调）。

    为什么不用 EnumWindows：它是「回调式」API，回调对象由 Python 创建并
    需要在调用期间保持存活。一旦在多线程（尤其是托盘回调线程）里发生
    GIL 切换导致回调被回收，枚举会中途夭折、只返回一部分甚至空表 ——
    这正是「窗口明明在，open_window() 却说没有」的真凶。
    链式遍历（GetTopWindow + GetWindow(GW_HWNDNEXT)）没有任何回调，
    在任何线程下行为一致。
    """
    if os.name != "nt":
        return
    user32 = ctypes.windll.user32
    user32.GetTopWindow.argtypes = [_wt.HWND]
    user32.GetTopWindow.restype = _wt.HWND
    user32.GetWindow.argtypes = [_wt.HWND, _wt.UINT]
    user32.GetWindow.restype = _wt.HWND
    user32.IsWindowVisible.argtypes = [_wt.HWND]
    user32.IsWindowVisible.restype = _wt.BOOL
    user32.GetWindowTextLengthW.argtypes = [_wt.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [_wt.HWND, _wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    GW_HWNDNEXT = 2
    hwnd = user32.GetTopWindow(None)
    seen = 0
    while hwnd and seen < 4096:
        seen += 1
        yield hwnd
        hwnd = user32.GetWindow(hwnd, GW_HWNDNEXT)


def _find_app_windows():
    """列出所有可见的矿机端 Edge app 窗口 hwnd（按标题匹配）。

    这是托盘「打开界面」幂等判断的基础：必须能可靠地枚举到已存在的窗口，
    否则每次点击都会新开一个，桌面上就堆出一排同名窗口。
    枚举失败时返回空列表（调用方要按「拿不到窗口」处理，不能当成功）。
    """
    if os.name != "nt":
        return []
    try:
        found = []
        for hwnd in _iter_top_windows():
            if not user32_visible(hwnd):
                continue
            n = user32_textlen(hwnd)
            if n:
                title = user32_text(hwnd, n)
                if _match_app_title(title):
                    found.append(hwnd)
        return found
    except Exception:  # noqa: BLE001
        return []


def _debug_window_titles():
    """列出当前所有可见顶层窗口的标题（排查枚举失手用）。"""
    if os.name != "nt":
        return []
    try:
        titles = []
        for hwnd in _iter_top_windows():
            if not user32_visible(hwnd):
                continue
            n = user32_textlen(hwnd)
            if n:
                titles.append((int(hwnd), user32_text(hwnd, n)))
        return titles
    except Exception:  # noqa: BLE001
        return []


def _keep_only_one_app_window():
    """把桌面上多余的矿机端 UI 窗口收敛成「只剩一个」。

    Edge app 窗口是独立进程，不受我们管辖；任何一次「打开界面」判定失手
    都会在桌面上多留一个窗口（用户看到的就是任务栏一排同名缩略图）。
    这里保留最后一个（最新打开的），其余发 WM_CLOSE 关掉。
    返回关闭数量。
    """
    wins = _find_app_windows()
    if len(wins) <= 1:
        return 0
    keep = wins[-1]
    closed = 0
    try:
        u32 = ctypes.windll.user32
        u32.PostMessageW.argtypes = [_wt.HWND, _wt.UINT, _wt.WPARAM, _wt.LPARAM]
        u32.PostMessageW.restype = _wt.BOOL
    except Exception:  # noqa: BLE001
        u32 = ctypes.windll.user32
    for h in wins[:-1]:
        try:
            if u32.PostMessageW(h, 0x0010, 0, 0):   # WM_CLOSE
                closed += 1
        except Exception:  # noqa: BLE001
            pass
    if closed:
        log_write("已收敛矿机端 UI 窗口：保留 1 个，关闭多余的 %d 个" % closed)
        time.sleep(0.6)
    return closed


def _close_app_windows():
    """关闭所有矿机端 UI 窗口（Edge app 是独立进程，不会随 os._exit 退出）。

    升级替换时旧实例 os._exit 只杀 Python，Edge 窗口会残留成显示停格
    页面的「僵尸窗口」；这里逐个发 WM_CLOSE 关掉。返回关闭数量。
    """
    if os.name != "nt":
        return 0
    try:
        user32 = ctypes.windll.user32
        targets = []

        @ctypes.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)
        def cb(hwnd, _lp):
            if user32.IsWindowVisible(hwnd):
                n = user32.GetWindowTextLengthW(hwnd)
                if n:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(hwnd, buf, n + 1)
                    if _match_app_title(buf.value):
                        targets.append(hwnd)
            return True

        user32.EnumWindows(cb, 0)
        closed = 0
        for h in targets:
            try:
                # WM_CLOSE：走 Edge 正常关窗路径（比 DestroyWindow 温和，无束权问题）
                if user32.PostMessageW(h, 0x0010, 0, 0):
                    closed += 1
            except Exception:  # noqa: BLE001
                pass
        if closed:
            log_write("已关闭 %d 个矿机端 UI 窗口（升级替换）" % closed)
            time.sleep(1.0)   # 给 Edge 一点退出时间，避免新实例复用到将死的窗口
        return closed
    except Exception:  # noqa: BLE001
        return 0


# 升级替换前的 UI 收尾钩子（run_gui 启动时注册：关托盘图标 + 关 UI 窗口）
_UI_TEARDOWN = None


def find_game_process(extra, procs=None):
    """匹配游戏进程，返回 (进程名, 游戏名)；无匹配返回 (None, None)。

    extra: 用户自定义进程名列表；procs: 传入进程名列表用于测试，缺省实时枚举。
    """
    procs = set(p.lower() for p in procs) if procs is not None else set(list_processes())
    if not procs:
        return None, None
    for exe, label in GAME_PROCESSES.items():
        if exe in procs:
            return exe, label
    for exe in extra or []:
        exe = (exe or "").strip().lower()
        if not exe:
            continue
        if exe in procs:
            return exe, exe
        # 允许用户在自定义输入框省略 .exe 后缀（如 DeltaForceClient-Win64-Shipping）
        if "." not in exe and (exe + ".exe") in procs:
            cand = exe + ".exe"
            return cand, cand
    return None, None


def log_write(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


# ---------------------------------------------------------------- 进程检测
# 本机其他挖矿程序会抢显卡，是「算力比别的软件低」最常见的真实原因；
# 重复运行的客户端实例同理。这里枚举进程 + 完整路径，把「不是自己拉的」找出来。

MINER_PROCESSES = {
    "xmrig.exe": "XMRig 门罗",
    "t-rex.exe": "T-Rex",
    "trex.exe": "T-Rex",
    "lolminer.exe": "lolMiner",
    "gminer.exe": "GMiner",
    "nbminer.exe": "NBMiner",
    "phoenixminer.exe": "PhoenixMiner",
    "teamredminer.exe": "TeamRedMiner",
    "excavator.exe": "NiceHash Excavator",
    "ethminer.exe": "Ethminer",
    "nanominer.exe": "Nanominer",
    "rigel.exe": "Rigel",
    "kawpowminer.exe": "kawpowminer",
    "cryptodredge.exe": "CryptoDredge",
    "srbminer-multi.exe": "SRBMiner-MULTI",
    "bzminer.exe": "BzMiner",
    "vminer.exe": "Vminer",
    "vminer-gui.exe": "Vminer",
    "minerstat.exe": "Minerstat",
}

_SELF_NAMES = {"bapiminer.exe", "miner_client.py"}
_mutex_handle = None


def acquire_single_instance(name="BaPiMinerClient"):
    """同机只允许一个客户端实例（重复实例各拉一个矿工，算力直接对半砍）。"""
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.windll.kernel32
        h = k32.CreateMutexW(None, False, ctypes.c_wchar_p("Local\\" + name))
        if not h:
            return True
        _mutex_handle = h          # 保活，进程退出自动释放
        return k32.GetLastError() != 183      # ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001
        return True


def _proc_image_path(k32, pid):
    try:
        # 显式声明签名：OpenProcess 默认 restype 是 32 位 int，
        # 64 位下 HANDLE 会被截断 → OpenProcess 拿不到有效句柄 → 路径全空
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_uint32)]
        k32.QueryFullProcessImageNameW.restype = ctypes.c_bool
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.c_uint(1024)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return buf.value
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass
    return ""


def list_processes():
    """枚举当前所有进程的 exe 文件名（小写列表）。非 Windows 或失败返回空表。

    旧接口，保留给「只需要进程名、不需要 pid/路径」的调用点；
    实际枚举走 list_processes_ex(with_path=False)，跳过逐进程 OpenProcess。
    """
    if os.name != "nt":
        return []
    try:
        return [p["name"] for p in list_processes_ex(with_path=False) if p.get("name")]
    except Exception:  # noqa: BLE001
        return []

class _PE32W(ctypes.Structure):
    """PROCESSENTRY32W —— 进程快照条目。

    必须用 MSVC 默认对齐（_pack_ = 8），字段偏移：
      dwSize 0 / cntUsage 4 / th32ProcessID 8 / th32DefaultHeapID 16 /
      th32ModuleID 24 / cntThreads 28 / th32ParentProcessID 32 /
      pcPriClassBase 36 / dwFlags 40 / szExeFile 44   （总长 568）

    ★ 曾经的严重 bug：这里误用 _pack_ = 4，把 th32DefaultHeapID 塞在偏移 12。
    它是 ULONG_PTR（8 字节），MSVC 会 8 字节对齐到偏移 16，
    于是其后所有字段整体前移 4 字节 —— th32ParentProcessID 落在 28，
    实际读到的是 cntThreads。

    后果不是「枚举为空」（szExeFile 在两种布局下偏移都是 44，名字照常正确），
    而是 **父 PID 被读成线程数**。这让 detect_conflicts 里
    「用 my_ppid 排除 PyInstaller onefile 双进程」彻底失效：
    同一份 exe 的引导父进程被当成「另一个重复实例」，
    客户端于是把自己的引导进程报成「BaPiMiner 重复实例」，用户无从排查。

    实测证据：同一份快照，392/393 个进程的 ppid 恰好等于同位置 cntThreads。
    """

    _fields_ = [
        ("dwSize", ctypes.c_uint),                  # 0
        ("cntUsage", ctypes.c_uint),                # 4
        ("th32ProcessID", ctypes.c_uint),           # 8
        ("th32DefaultHeapID", ctypes.c_uint64),     # 16
        ("th32ModuleID", ctypes.c_uint),            # 24
        ("cntThreads", ctypes.c_uint),              # 28
        ("th32ParentProcessID", ctypes.c_uint),     # 32
        ("pcPriClassBase", ctypes.c_int32),         # 36
        ("dwFlags", ctypes.c_uint),                 # 40
        ("szExeFile", ctypes.c_wchar * 260),        # 44
    ]


def list_processes_ex(with_path=True):
    """枚举进程：[{pid, ppid, name, path}]。with_path=False 时跳过完整路径查询，减少句柄打开开销。"""
    if os.name != "nt":
        return []
    out = []
    try:
        k32 = ctypes.windll.kernel32
        # 显式声明签名：否则 64 位下 HANDLE 会被按 32 位 int 截断
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32W)]
        k32.Process32FirstW.restype = ctypes.c_bool
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32W)]
        k32.Process32NextW.restype = ctypes.c_bool
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            log_write("进程快照(ex)创建失败 err=%s" % k32.GetLastError())
            return []
        pe = _PE32W()
        pe.dwSize = ctypes.sizeof(_PE32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            pid = int(pe.th32ProcessID)
            name = pe.szExeFile.lower()
            if pid and name:
                out.append({"pid": pid, "ppid": int(pe.th32ParentProcessID),
                            "name": name,
                            "path": _proc_image_path(k32, pid) if with_path else ""})
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
        k32.CloseHandle(snap)
    except Exception as e:  # noqa: BLE001
        log_write("进程枚举(ex)异常: %r" % e)
        return []
    return out


def _managed_kernel_exes():
    """受客户端托管的挖矿内核可执行文件名集合（小写）。"""
    return {k.get("exe", "").lower() for k in KERNELS.values() if k.get("exe")}


def _collect_descendant_pids(root_pids, procs=None):
    """按父子进程链找出 root_pids 的全部子孙 PID（不含 root_pids 自身）。"""
    roots = {int(p) for p in (root_pids or ()) if p}
    if not roots:
        return set()
    procs = procs if procs is not None else list_processes_ex(with_path=False)
    children = {}
    for p in procs:
        try:
            pid = int(p.get("pid") or 0)
            ppid = int(p.get("ppid") or 0)
        except (TypeError, ValueError):
            continue
        if pid and ppid and pid != ppid:
            children.setdefault(ppid, []).append(pid)
    desc = set()
    stack = list(roots)
    while stack:
        cur = stack.pop()
        for ch in children.get(cur, ()):
            if ch not in desc and ch not in roots:
                desc.add(ch)
                stack.append(ch)
    return desc


def _terminate_pids(pids, use_tree=True):
    """在 Windows 上强杀给定 PID（优先 taskkill 整棵进程树，再 Win32 TerminateProcess 兜底）。"""
    if os.name != "nt":
        return
    targets = sorted({int(p) for p in (pids or ()) if p})
    if not targets:
        return
    if use_tree:
        for pid in targets:
            try:
                run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
            except Exception:  # noqa: BLE001
                pass
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k32.TerminateProcess.restype = ctypes.c_bool
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        for pid in targets:
            try:
                h = k32.OpenProcess(0x0001, False, pid)   # PROCESS_TERMINATE
                if h:
                    k32.TerminateProcess(h, 1)
                    k32.CloseHandle(h)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


def kill_orphan_kernels(exclude_pids=(), procs=None, wait=True):
    """清掉不属于当前受控进程树的孤儿/重复挖矿内核（防多内核同时占卡）。

    正常路径下唯一在跑的挖矿内核应当是 exclude_pids 及其后代子进程；
    如果因为子进程脱离（如 BzMiner 外壳+worker）、自更新 os._exit(0)、崩溃重启或
    人工误开了另一份内核导致本机出现多余内核，会抢占显卡显存与算力。
    这里整棵树清场后只保留 exclude_pids 家族。
    """
    if os.name != "nt" and procs is None:
        return []
    names = _managed_kernel_exes()
    if not names:
        return []
    snap = procs if procs is not None else list_processes_ex(with_path=False)
    excl = {int(p) for p in (exclude_pids or ()) if p}
    # 未持有单实例锁（如从源码跑 --selftest）时，若本机正跑着独立 BaPiMiner.exe，
    # 不得误杀它名下的内核进程树。
    if procs is None and _mutex_handle is None:
        me = os.getpid()
        for p in snap:
            try:
                pid = int(p.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if pid and pid != me and (p.get("name") or "").lower() == "bapiminer.exe":
                excl.add(pid)
    active_tree = excl | _collect_descendant_pids(excl, procs=snap)
    strays = []
    for p in snap:
        try:
            pid = int(p.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid and (p.get("name") or "").lower() in names and pid not in active_tree:
            strays.append((pid, p.get("name") or ""))
    if not strays:
        return []
    target_pids = {pid for pid, _nm in strays}
    desc = _collect_descendant_pids(target_pids, procs=snap) - active_tree
    all_kill = target_pids | desc
    if procs is None:
        _terminate_pids(target_pids, use_tree=True)
        if desc:
            _terminate_pids(desc, use_tree=False)
    killed = ["%s(pid=%d)" % (nm, pid) for pid, nm in strays]
    for dpid in sorted(desc):
        killed.append("child(pid=%d)" % dpid)
    log_write("清理残留/孤儿挖矿内核：%s（确保单内核独占显卡）" % ", ".join(killed))
    if wait and procs is None:
        time.sleep(0.8)
    return killed


def detect_conflicts(own_pids=(), own_dirs=(), procs=None):
    """找本机其他挖矿程序与其他客户端实例。

    返回 [{pid, name, label, path, kind}]，kind: miner（第三方/孤儿矿工）/ dup（重复实例）。
    只有「属于当前受控进程（own_pids）及其后代子进程」才算我们自己的矿工；
    同目录下已脱离控制的孤儿内核进程也会被识别出来，不再盲目跳过。
    """
    procs = procs if procs is not None else list_processes_ex()
    own = {int(p) for p in (own_pids or ()) if p}
    own_desc = _collect_descendant_pids(own, procs=procs)
    me = os.getpid()
    # PyInstaller onefile 双进程：引导父进程 → 主进程，同名同 exe。
    # 只排除自身 PID 会把另一半误报成「重复实例」，这里双向排除父子关系。
    my_ppid = 0
    for p in procs:
        try:
            if int(p.get("pid") or 0) == me:
                my_ppid = int(p.get("ppid") or 0)
                break
        except (TypeError, ValueError):
            pass
    family = {me, my_ppid} | own | own_desc

    # ★ 双保险：onefile 的引导父进程与主进程是同一个 exe 文件。
    #   父进程退出后 ppid 会变成孤儿标记（不可靠），或因权限读不到真实父 PID，
    #   此时仅靠 my_ppid 排除会失效 → 把自己的 exe 误报成「重复实例」。
    #   再加一条「同一 exe 路径 + 同一启动批次」的判定兜底。
    my_path = ""
    try:
        my_path = os.path.normcase(os.path.abspath(EXE_PATH)) if EXE_PATH else ""
    except Exception:  # noqa: BLE001
        my_path = ""
    if not my_path:
        try:
            my_path = os.path.normcase(os.path.abspath(sys.argv[0] or ""))
        except Exception:  # noqa: BLE001
            my_path = ""

    out = []
    for p in procs:
        try:
            pid = int(p.get("pid") or 0)
            ppid = int(p.get("ppid") or 0)
        except (TypeError, ValueError):
            continue
        name = (p.get("name") or "").lower()
        if not pid or pid in family:
            continue
        path = p.get("path") or ""
        np = os.path.normcase(os.path.abspath(path)) if path else ""
        label = MINER_PROCESSES.get(name)
        if label:
            out.append({"pid": pid, "name": name, "label": label,
                        "path": path, "kind": "miner"})
        elif name in _SELF_NAMES and ppid != me:
            # 同名 exe 进程：先判断它是不是「我们自己这一家」。
            # onefile 打包的引导进程与主进程 exe 路径完全相同，
            # 且引导进程是主进程的父进程 —— 这属于同一个实例，不能报重复。
            # 判定顺序：
            #   ① 它是我自己的子进程（ppid == me）→ 我们自己拉起的
            #   ② 它是我的父进程（pid == my_ppid）→ onefile 引导进程
            #   ③ exe 路径与我完全相同，且它的父进程链能追到我 → 同一实例家族
            # 都不满足 → 才是真正的重复实例（另一个独立跑的客户端）
            if ppid == me:
                continue
            if pid == my_ppid:
                continue
            # 同一个 exe 文件 = 我们自己（onefile 的引导进程/主进程，或刚被替换的旧进程）。
            # 单实例互斥锁已经保证全机只有一个客户端在跑，这里再做一次路径比对：
            # 启动瞬间进程表可能还没写全父子关系，仅靠 ppid 会把另一半误报成
            # 「重复实例」，用户看到的就是「检测到本程序重复实例」的无意义警告。
            if my_path and np == my_path:
                continue
            if my_path and np == my_path and _is_same_instance_family(pid, me, procs):
                continue
            out.append({"pid": pid, "name": name, "label": "BaPiMiner 重复实例",
                        "path": path, "kind": "dup"})
    return out


def _is_same_instance_family(pid, me, procs):
    """判断 pid 是否与 me 同属一个实例家族。

    从 me 沿父进程链往上追，看是否经过 pid。
    PyInstaller onefile 的进程树是：
        启动器 → 引导进程(bootloader) → 主进程(python)
    引导进程是主进程的**父**，因此它必然出现在我的祖先链上，
    属于同一个实例，绝不能报成「重复实例」。
    """
    by_pid = {}
    for p in procs:
        try:
            by_pid[int(p.get("pid") or 0)] = int(p.get("ppid") or 0)
        except (TypeError, ValueError):
            continue
    cur = me
    for _ in range(8):          # 最多向上追 8 层，防御环形引用
        if cur == pid:
            return True
        nxt = by_pid.get(cur, 0)
        if not nxt or nxt == cur:
            return False
        cur = nxt
    return False


def kill_pids(pids):
    """结束进程，返回 {pid: ok}。"""
    res = {}
    if os.name != "nt":
        return res
    try:
        k32 = ctypes.windll.kernel32
    except Exception:  # noqa: BLE001
        return res
    for pid in pids:
        try:
            h = k32.OpenProcess(0x0001, False, int(pid))   # PROCESS_TERMINATE
            if not h:
                res[int(pid)] = False
                continue
            ok = bool(k32.TerminateProcess(h, 1))
            k32.CloseHandle(h)
            res[int(pid)] = ok
        except Exception:  # noqa: BLE001
            res[int(pid)] = False
    return res


# ---------------------------------------------------------------- 命令组装

def build_cmd(kernel, kernel_dir, algo_label, pool_url, wallet, worker):
    """返回 (exe_path, [args])；配置不完整时抛 ValueError。"""
    k = KERNELS.get(kernel)
    if not k:
        raise ValueError("未知内核: %s" % kernel)
    if not kernel_dir or not os.path.isdir(kernel_dir):
        raise ValueError("请先选择内核目录（含 %s）" % k["exe"])
    exe = os.path.join(kernel_dir_for(kernel, kernel_dir), k["exe"])
    if not os.path.isfile(exe):
        raise ValueError("未找到 %s，请确认内核目录" % exe)
    algo = ALGOS.get(algo_label)
    if not algo:
        raise ValueError("未知算法: %s" % algo_label)
    if not pool_url:
        raise ValueError("请填写矿池地址")
    if not is_official_pool_url(pool_url):
        raise ValueError("已关闭自定义矿池，仅允许内置官方矿池节点，请在配置中重新选择")
    if not wallet:
        raise ValueError("请填写钱包地址")
    w = (wallet or "").strip()
    if kernel == "SRBMiner-MULTI":
        args = ["--algorithm", algo, "--pool", pool_url, "--wallet", "%s.%s" % (w, worker),
                "--api-enable", "--api-port", str(k["api_port"]), "--disable-cpu"]
    elif kernel == "WildRig":
        # wildrig 语法：--algo/--url/--user；worker 名跟在钱包后用点分隔；
        # API 无需 --api-enable，--api-port 直接指定端口（17799 避免与默认 9999 冲突）。
        args = ["--algo", algo, "--url", pool_url, "--user", "%s.%s" % (w, worker),
                "--pass", "x", "--api-port", str(k["api_port"])]
    else:
        # BzMiner：-w 是钱包地址，矿机名必须用 --worker（旧代码写成 -r 会解析错），
        # HTTP API 没有 --http_* 命令行开关，只能走 --set 键值。
        args = ["-a", algo, "-p", pool_url, "-w", w, "--worker", worker,
                "--set", "http_enabled=true", "--set", "http_port=%d" % k["api_port"]]
    return exe, args


# ---------------------------------------------------------------- 采集/解析

GPU_DIAG = ""           # 最近一次显卡检测失败或异常的原因（界面用，空串表示正常）
_GPU_MAX_SEEN = 0       # 本进程历史上见到的最大显卡数量，用于检测偶发少卡
_GPU_LAST_WARN_N = -1   # 避免同一掉卡状态每 10 秒刷屏日志


def _nvidia_smi_bin():
    """定位 nvidia-smi 可执行文件（优先 PATH，兜底常见安装路径）。"""
    hit = shutil.which("nvidia-smi")
    if hit:
        return hit
    if os.name == "nt":
        for p in (
            r"C:\Windows\System32\nvidia-smi.exe",
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ):
            if os.path.isfile(p):
                return p
    return "nvidia-smi"


def _decode_cmd_out(raw):
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        enc = "gbk" if os.name == "nt" else "utf-8"
        return raw.decode(enc, "replace")


def _parse_nvidia_smi_csv(out):
    """逐行容错解析 nvidia-smi CSV；支持型号含逗号、去重并按 index 升序。"""
    def _f(v):
        try:
            x = float(v)
            return x if x == x else 0.0  # 排除 NaN
        except (TypeError, ValueError):
            return 0.0

    by_idx = {}
    for line in (out or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 8:
            continue
        try:
            idx = int(parts[0])
        except (TypeError, ValueError):
            continue
        if idx < 0:
            continue
        # 末 6 列固定为 temp/util/mem_used/mem_total/fan/power；中间拼接兼容型号含逗号
        model = ", ".join(parts[1:-6]).strip()
        tail = parts[-6:]
        by_idx[idx] = {
            "index": idx, "model": model,
            "temp": _f(tail[0]), "util": _f(tail[1]),
            "mem_used": _f(tail[2]), "mem_total": _f(tail[3]),
            "fan": _f(tail[4]), "power": _f(tail[5]),
        }
    return [by_idx[k] for k in sorted(by_idx)]


def _stderr_has_gpu_error(err):
    el = (err or "").lower()
    return any(k in el for k in (
        "gpu is lost", "unable to determine", "couldn't communicate",
        "driver error", "nvml", "err!", "failed",
    ))


def query_gpus(retries=2, timeout=15):
    """列显卡（带重试、单行容错、保留 stderr 诊断及少卡告警）。"""
    global GPU_DIAG, _GPU_MAX_SEEN, _GPU_LAST_WARN_N
    bin_path = _nvidia_smi_bin()
    cmd = [bin_path, "--query-gpu=index,name,temperature.gpu,utilization.gpu,"
           "memory.used,memory.total,fan.speed,power.draw",
           "--format=csv,noheader,nounits"]
    best_gpus, best_rc, best_err, best_out = [], -1, "", ""
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                               startupinfo=hidden_startupinfo(),
                               creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
        except FileNotFoundError:
            GPU_DIAG = "找不到 nvidia-smi：本机没装 NVIDIA 驱动，或本来就没有 NVIDIA 显卡"
            return []
        except subprocess.TimeoutExpired:
            best_err = "调用 nvidia-smi 超时（>%ds）" % timeout
            if attempt + 1 < attempts:
                time.sleep(0.4)
                continue
            break
        except Exception as e:  # noqa: BLE001
            best_err = "调用 nvidia-smi 失败：%s" % e
            if attempt + 1 < attempts:
                time.sleep(0.4)
                continue
            break
        out = _decode_cmd_out(r.stdout)
        err = _decode_cmd_out(r.stderr)
        gpus = _parse_nvidia_smi_csv(out)
        # 取有效卡数最多的一次；卡数相同时优先返回码 0 且 stderr 干净的结果
        cand_key = (len(gpus), int(r.returncode == 0), int(not _stderr_has_gpu_error(err)))
        best_key = (len(best_gpus), int(best_rc == 0), int(not _stderr_has_gpu_error(best_err)))
        if attempt == 0 or cand_key > best_key:
            best_gpus, best_rc, best_err, best_out = gpus, r.returncode, err, out
        need_retry = (
            r.returncode != 0
            or not gpus
            or _stderr_has_gpu_error(err)
            or (_GPU_MAX_SEEN > 0 and len(gpus) < _GPU_MAX_SEEN)
        )
        if not need_retry:
            break
        if attempt + 1 < attempts:
            time.sleep(0.4)

    first_err = ((best_err or best_out).strip().splitlines() or [""])[0][:140]
    if not best_gpus:
        if "couldn't communicate" in (best_err or "").lower() \
                or "unable to determine" in (best_err or "").lower():
            GPU_DIAG = "NVIDIA 驱动异常（nvidia-smi 连不上驱动），建议重装驱动或重启"
        elif first_err:
            GPU_DIAG = ("nvidia-smi 报错：" + first_err) if best_rc != 0 else first_err
        else:
            GPU_DIAG = "nvidia-smi 无输出（驱动可能没就绪）"
        if _GPU_MAX_SEEN > 0 and _GPU_LAST_WARN_N != 0:
            _GPU_LAST_WARN_N = 0
            log_write("⚠ 检测到显卡数量变少：0/%d 张（%s）" % (_GPU_MAX_SEEN, GPU_DIAG))
        return []

    if len(best_gpus) > _GPU_MAX_SEEN:
        _GPU_MAX_SEEN = len(best_gpus)
        _GPU_LAST_WARN_N = len(best_gpus)

    if len(best_gpus) < _GPU_MAX_SEEN:
        GPU_DIAG = "检测到显卡变少：%d/%d 张%s" % (
            len(best_gpus), _GPU_MAX_SEEN,
            ("；" + first_err) if (_stderr_has_gpu_error(best_err) and first_err) else "",
        )
        if _GPU_LAST_WARN_N != len(best_gpus):
            _GPU_LAST_WARN_N = len(best_gpus)
            log_write("⚠ " + GPU_DIAG)
    elif _stderr_has_gpu_error(best_err) and first_err:
        GPU_DIAG = "nvidia-smi 告警：" + first_err
    else:
        GPU_DIAG = ""
        _GPU_LAST_WARN_N = len(best_gpus)
    return best_gpus


MAX_GPU_THS = 2000.0   # 单卡算力上限（TH/s），拦截 uint64 下溢（~1.84e7）等脏值
MAX_RIG_THS = 20000.0  # 单机算力上限（TH/s），拦截内核异常暴冲/下溢脏值


def _to_ths(v):
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        if isinstance(v, bool):
            return 0.0
        val = float(v) * UNIT_THS[""]
        return val if math.isfinite(val) and 0.0 < val <= MAX_RIG_THS else 0.0
    if isinstance(v, dict):
        for k in ("value", "val", "hashrate", "total"):
            if k in v:
                return _to_ths(v[k])
        return 0.0
    m = re.search(r"([\d.]+)\s*([HKGTM])?H/s", str(v), re.I)
    if m:
        val = float(m.group(1)) * UNIT_THS.get((m.group(2) or "").upper(), UNIT_THS[""])
        return val if math.isfinite(val) and 0.0 < val <= MAX_RIG_THS else 0.0
    try:
        val = float(v) * UNIT_THS[""]
        return val if math.isfinite(val) and 0.0 < val <= MAX_RIG_THS else 0.0
    except (TypeError, ValueError):
        return 0.0


def _walk(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield ("%s.%s" % (path, k), k, v)
            yield from _walk(v, "%s.%s" % (path, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:16]):
            yield from _walk(v, "%s[%d]" % (path, i))


def _flatten_hr(obj, path="", key=""):
    """像 _walk 一样遍历，但把数组里的标量也吐出来。

    hashrate 常是 [10 秒, 60 秒, 15 分钟] 数组，_walk 会跳过数组内的数字，
    导致整台机的算力取不到值。这里保留数组下标以区分窗口。
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = "%s.%s" % (path, k)
            yield (p, k, v)
            yield from _flatten_hr(v, p, k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:16]):
            p = "%s[%d]" % (path, i)
            if isinstance(v, (dict, list)):
                yield from _flatten_hr(v, p, key)
            else:
                yield (p, key, v)


def _hr_candidates(data):
    """收集 hashrate 候选并打分。

    SRBMiner/BzMiner 的 API 里 hashrate 有多处（总量/每卡/CPU），且总量常是
    [10 秒, 60 秒, 15 分钟] 的数组。取「第一个命中的字段」会拿到 10 秒瞬时值、
    甚至只拿到单张卡，看起来就像算力偏低。这里按路径打分：total 优先、
    单卡/CPU 降权，同一字段的多个窗口取最后一个（最长的 15 分钟窗口最稳）。
    """
    groups = {}
    for path, k, v in _flatten_hr(data):
        kl, pl = k.lower(), path.lower()
        if not (re.search(r"hashrate|hash_rate|performance", kl)
                or "hashrate" in pl or "hash_rate" in pl):
            continue
        if "unit" in kl or isinstance(v, (list, dict)):
            continue
        val = _to_ths(v)
        if val <= 0:
            continue
        norm = re.sub(r"\[\d+\]", "[]", pl)
        mt = re.search(r"\[(\d+)\]", pl)
        idx = int(mt.group(1)) if mt else -1
        score = 0
        if "total" in norm:
            score += 100
        if "summary" in norm or "miner" in norm:
            score += 20
        if "gpu" in norm or "device" in norm or "card" in norm:
            score -= 40
        if "cpu" in norm:
            score -= 120
        if isinstance(v, str):
            score += 10      # "123.4 MH/s" 这种带单位串比裸数字可信
        prev = groups.get(norm)
        if prev is None or idx >= prev[0]:
            groups[norm] = (idx, val, score)
    return [(s, v) for (_i, v, s) in groups.values()]


def _best_hashrate(data):
    cands = _hr_candidates(data)
    if not cands:
        return 0.0
    cands.sort(key=lambda x: (-x[0], -x[1]))
    # round 到 9 位：KH/s 级别的值约 1e-8 TH/s，round(x,3) 会直接归零
    return round(cands[0][1], 9)


_GPU_RATE_BAD_KEY_RE = re.compile(
    r"(?:eff|watt|ratio|per_w|unit|target|stale|invalid|reject|accept|error|count|temp|fan|power|mem|volt|clock|bus|idx|index|diff)",
    re.I,
)


_API_REDACT_RE = re.compile(
    r"(?:wallet|user|worker|pass|pwd|pool|login|email|auth|token|secret|url|address|rig_id|worker_id)",
    re.I,
)


def _redact_miner_api(obj, key=""):
    """递归脱敏内核 API JSON 中的钱包、矿池与凭据字符串，仅保留结构与数值。"""
    if isinstance(obj, dict):
        return {str(k): _redact_miner_api(v, str(k)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_miner_api(x, key) for x in obj[:32]]
    if isinstance(obj, str) and key and _API_REDACT_RE.search(key):
        return "<redacted>" if obj else ""
    return obj


def _is_non_gpu_device(dev):
    if not isinstance(dev, dict):
        return False
    t = str(dev.get("type") or dev.get("kind") or "").strip().lower()
    nm = str(dev.get("name") or dev.get("model") or "").strip().lower()
    if t == "cpu" or nm == "cpu":
        return True
    if any(k in nm for k in ("intel(r)", "intel ", "uhd graphics", "hd graphics", "iris ", "radeon(tm) graphics")):
        return True
    return False


def _filter_miner_devices(data, n):
    """若矿工 API（如 BzMiner）的 devices[] 含 CPU/核显导致数量 > n，先滤出独显再按索引取。"""
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        return data
    devs = data["devices"]
    if len(devs) <= n:
        return data
    filtered = [d for d in devs if not _is_non_gpu_device(d)]
    if filtered and len(filtered) != len(devs):
        copy_d = dict(data)
        copy_d["devices"] = filtered
        return copy_d
    return data


def parse_gpu_rates(data, n):
    """取每张卡的算力，按 GPU 索引归位（长度 = n）。

    对多字段 API（如 BzMiner /api/snapshot）按字段可信度打分，
    避免后置的效率/能耗比/子矿池等衍生字段把真实单卡算力覆盖成极小值；
    同时兼容 SRBMiner algorithms[0].hashrate.gpu 与 WildRig hashrate.threads。
    """
    if n <= 0:
        return []
    data = _filter_miner_devices(data, n)
    best = {}  # idx -> (score, seq, val)
    seq = 0

    def _put(idx, val, score):
        nonlocal seq
        if idx < 0 or not math.isfinite(val) or val <= 0 or val > MAX_GPU_THS:
            return
        seq += 1
        prev = best.get(idx)
        # 高分字段优先；同分保留更靠后的窗口（如 [10s, 60s, 15m] 中的 15m）
        if prev is None or score > prev[0] or (score == prev[0] and seq > prev[1]):
            best[idx] = (score, seq, float(val))

    # 1) SRBMiner 3.8.3+：algorithms[0].hashrate.gpu = {"gpu0": H/s, ...}（无核显台式机 0 起始）
    #    或 {"gpu1": H/s, ...}（带核显笔记本等跳过 gpu0 的 1 起始），按是否存在 gpu0 键动态对齐
    try:
        algs = data.get("algorithms") if isinstance(data, dict) else None
        if isinstance(algs, list) and algs:
            hr = (algs[0] or {}).get("hashrate") or {}
            g = hr.get("gpu") if isinstance(hr.get("gpu"), dict) else {}
            gpu_entries = []
            gpu_nums = []
            for k, v in g.items():
                mt = re.fullmatch(r"gpu(\d+)", str(k), re.I)
                if not mt:
                    continue
                gnum = int(mt.group(1))
                gpu_nums.append(gnum)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    gpu_entries.append((gnum, float(v) * 1e-12))
            if gpu_nums:
                offset = 0 if 0 in gpu_nums else 1
                if offset == 1 and len(gpu_nums) == 1 and n == 1:
                    offset = gpu_nums[0]
                for gnum, val_ths in gpu_entries:
                    _put(gnum - offset, val_ths, 95)
    except Exception:  # noqa: BLE001
        pass

    # 2) WildRig / XMRig 风格：hashrate.threads = [[10s, 60s, 15m], ...]
    try:
        hr_obj = data.get("hashrate") if isinstance(data, dict) else None
        threads = hr_obj.get("threads") if isinstance(hr_obj, dict) else None
        if isinstance(threads, list):
            for ti, item in enumerate(threads):
                vals = item if isinstance(item, list) else [item]
                pos_vals = [_to_ths(x) for x in vals if _to_ths(x) > 0]
                if pos_vals:
                    _put(ti, pos_vals[-1], 80)
    except Exception:  # noqa: BLE001
        pass

    # 3) 通用遍历（SRBMiner algorithms[0].hashrate.gpu[i] / BzMiner devices[i].hashrate 等）
    for path, k, v in _flatten_hr(data):
        pl, kl = path.lower(), k.lower()
        if not (re.search(r"hashrate|hash_rate|performance", kl) or "hashrate" in pl):
            continue
        if isinstance(v, (list, dict)) or _GPU_RATE_BAD_KEY_RE.search(kl):
            continue
        mt = re.search(r"(?:gpus?|devices?|cards?)\[(\d+)\]", pl)
        if not mt:
            continue
        tail = pl[mt.end():]
        if any(seg in tail for seg in (".pool", ".pools[", ".share", ".eff", ".watt", ".diff")):
            continue
        val = _to_ths(v)
        if val <= 0:
            continue
        # 直属 devices[i].hashrate / gpu[i][w] 评分最高，避免被子字段或模糊字段覆盖
        if re.fullmatch(r"(?:\[\d+\])?", tail):
            score = 88
        elif re.fullmatch(r"\.(?:hashrate|hash_rate|performance|gpu_hashrate)(?:\[\d+\])?", tail):
            score = 85
        elif re.fullmatch(r"\.(?:hashrate|hash_rate)(?:_\d+[smh]|_avg|avg)?", tail):
            score = 70
        elif kl in ("hashrate", "hash_rate", "performance"):
            score = 60
        else:
            score = 35
        _put(int(mt.group(1)), val, score)

    return [round(best[i][2], 3) if i in best else 0.0 for i in range(n)]


def map_gpu_rates(gpus, rates):
    """把 per-GPU 算力映射回 gpus 列表（兼容中间卡掉线导致 index 空洞，如 [0, 2]）。"""
    if not gpus:
        return
    rates = rates or []
    indices = [int(g.get("index") or 0) for g in gpus]
    contiguous = (indices == list(range(len(gpus))))
    for pos, g in enumerate(gpus):
        idx = indices[pos]
        if contiguous:
            g["ths"] = rates[idx] if idx < len(rates) else 0.0
        elif pos < len(rates):
            # 索引有空洞时优先按活跃槽位顺序匹配（避免 #2 越界成 0.0）
            g["ths"] = rates[pos]
        elif idx < len(rates):
            g["ths"] = rates[idx]
        else:
            g["ths"] = 0.0


def s_ok(v):
    """是不是有效数字（排除 bool / None / 字符串）。"""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def parse_miner(api_type, data):
    m = {"ths": 0.0, "accepted": 0, "rejected": 0, "uptime": None, "algo": None, "pool": None}
    m["ths"] = _best_hashrate(data)
    # ---- WildRig 0.51.x 专段（线上实测 API 结构）：
    #   results.shares_good   标量——有效份额总数（唯一可信口径）
    #   results.shares_accepted/rejected/ignored  按矿池连接下标的数组；
    #   不少池（如 pearlhash）不回 ACK，accepted 数组恒 0，若与 shares_good 相加会双计数。
    #   故：有效只取 shares_good，拒绝取 shares_rejected 数组合计。与下方通用遍历不重叠。
    res = data.get("results") if isinstance(data, dict) else None
    if isinstance(res, dict):
        g = res.get("shares_good")
        if isinstance(g, (int, float)) and not isinstance(g, bool):
            m["accepted"] += int(g)
        for rk in ("shares_rejected", "shares_bad"):
            rv = res.get(rk)
            if isinstance(rv, list):
                m["rejected"] += sum(int(x) for x in rv
                                     if isinstance(x, (int, float)) and not isinstance(x, bool))
            elif isinstance(rv, (int, float)) and not isinstance(rv, bool):
                m["rejected"] += int(rv)
    # ---- SRBMiner 3.8.3+ 新结构：algorithms[{name, pool{pool,uptime}, shares{accepted,rejected}, hashrate{...}}]
    algs = data.get("algorithms") if isinstance(data, dict) else None
    if isinstance(algs, list) and algs and isinstance(algs[0], dict):
        a0 = algs[0]
        if m["algo"] is None and isinstance(a0.get("name"), str):
            m["algo"] = a0["name"]
        pl = a0.get("pool") if isinstance(a0.get("pool"), dict) else {}
        if m["pool"] is None and isinstance(pl.get("pool"), str):
            m["pool"] = pl["pool"]
        if m["uptime"] is None and isinstance(pl.get("uptime"), (int, float)):
            m["uptime"] = int(pl["uptime"])
        sh = a0.get("shares") if isinstance(a0.get("shares"), dict) else {}
        if s_ok(sh.get("accepted")):
            m["accepted"] = int(sh["accepted"])
        if s_ok(sh.get("rejected")):
            m["rejected"] = int(sh["rejected"])
    # ---- 通用遍历（SRBMiner shares.accepted / BzMiner devices[].accepted 等格式）
    for _path, k, v in _walk(data):
        kl = k.lower()
        pl = _path.lower()
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if ("accepted" in kl and "share" in kl) or kl == "accepted" \
                    or (kl == "good" and "share" in pl):   # wildrig 旧猜：shares.good
                m["accepted"] += int(v)
            elif "rejected" in kl or (kl == "bad" and "share" in pl):
                m["rejected"] += int(v)
            elif kl == "uptime" and m["uptime"] is None:
                m["uptime"] = int(v)
        elif isinstance(v, str):
            if m["algo"] is None and kl in ("algorithm", "algo"):
                m["algo"] = v
            if m["pool"] is None and kl in ("pool", "pool_url") and ":" in v:
                m["pool"] = v
    return m


def poll_miner_api(api_type, port, ngpu=0):
    url = "http://127.0.0.1:%d/%s" % (port, "api/snapshot" if api_type == "bzminer" else "")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "bapiminer-client/1.0"})
        with _open(req, 6) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        m = parse_miner(api_type, data)
        rates = parse_gpu_rates(data, ngpu)
        m["gpu_rates"] = rates
        # WildRig 0.52.x 实测在部分 3 卡机（如 eee）上 hashrate.total 会漏算 #0，
        # 仅返回 #1+#2，而 hashrate.threads 已含全部 3 卡真实算力；此处按单卡合计兜底修正。
        if api_type == "wildrig" and len(rates) >= 2 and all(x > 0 for x in rates):
            rate_sum = sum(rates)
            if rate_sum > (m.get("ths") or 0.0) * 1.05:
                m["ths"] = round(rate_sum, 9)
        m["alive"] = True
        m["type"] = api_type
        return m
    except Exception as e:  # noqa: BLE001
        return {"type": api_type, "alive": False, "error": "%s: %s" % (e.__class__.__name__, e),
                "ths": 0.0, "accepted": 0, "rejected": 0, "gpu_rates": []}


_opener_local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_opener_direct = _opener_local


def _is_local_url(url):
    try:
        h = (urllib.parse.urlparse(url).hostname or "").lower()
        return h in ("127.0.0.1", "localhost", "::1") \
            or h.startswith("192.168.") or h.startswith("10.") or h.startswith("172.")
    except Exception:  # noqa: BLE001
        return False


def _open(req, timeout):
    """直连优先，绕过系统代理；仅在公网地址直连网络失败且存在代理时才回退代理。

    Windows 常见代理软件（Clash / v2rayN 等）开启系统代理后会接管全部 HTTP 请求，
    但代理节点常无法转发中控非标端口（如 8099）导致 502 Bad Gateway。
    直连优先既能免疫代理 502、保留矿机真实出口 IP，又能在必须走企业代理的环境自动回退。
    """
    if _is_local_url(req.full_url):
        return _opener_direct.open(req, timeout=timeout)
    try:
        return _opener_direct.open(req, timeout=timeout)
    except urllib.error.HTTPError:
        # 已连上真实中控但服务端返回 4xx/5xx，不经代理重试（避免重复 POST 或掩盖鉴权错误）
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as direct_err:
        if not urllib.request.getproxies():
            raise
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except Exception:  # noqa: BLE001
            raise direct_err


def http_json(url, timeout=10, method="GET", payload=None, headers=None):
    data = json.dumps(payload).encode() if payload is not None else None
    h = {"User-Agent": "bapiminer-client/1.0"}
    if payload is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with _open(req, timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


_rate_cache = {"rate": 0.0, "cny": 0.0, "wallet": None, "src": "", "ts": 0.0}


# ---------------------------------------------------------------- 内核自动下载
# 矿机端往往直连不上境外源，由中控（NAS）代下缓存后转发。

def http_download(url, dest, timeout=1800, headers=None, meta=None):
    h = {"User-Agent": "bapiminer-client/1.0"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, method="GET")
    with _open(req, timeout) as r, open(dest, "wb") as f:
        if isinstance(meta, dict):
            for hk in ("X-Kernel-Version", "X-Kernel-Name", "X-Kernel-Key"):
                meta[hk] = r.headers.get(hk) or ""
        total = 0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            total += len(chunk)
            f.write(chunk)
    return total


def http_get_bytes(url, timeout=180, headers=None, deadline=240):
    """整包读进内存（内核 zip 最大 ~95MB），不做任何磁盘临时文件。

    ★ 必须有「总时限」：只设 socket timeout 时，连接若一直慢慢滴数据就不会触发，
      实测把 update_kernel 卡了半小时，命令轮询线程被占住，后续命令全变 pending。
    """
    h = {"User-Agent": "bapiminer-client/1.0"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, method="GET")
    end = time.time() + max(30, deadline)
    buf = []
    with _open(req, timeout) as r:
        while True:
            if time.time() > end:
                raise OSError("下载超时（超过 %d 秒）" % deadline)
            b = r.read(1 << 16)
            if not b:
                break
            buf.append(b)
    return b"".join(buf)


# ---------------------------------------------------------------- 客户端自更新
# 中控 /api/client_latest 给出最新 exe 的 sha256；本机 exe 指纹不一致就静默替换重启。
# 替换交给一个 cmd 脚本：用「旧 exe 能否改名」判断进程真正退出，比查 PID 稳。

UPDATE_BAT = "_update_client.bat"
_UPDATE_LOCK_FILE = os.path.join(BASE, ".update.lock")
_UPDATE_THREAD_LOCK = threading.Lock()


def _silent_remove(p):
    try:
        if p and os.path.exists(p):
            os.remove(p)
    except OSError:
        pass


def exe_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch_signed_manifest(server, timeout=12):
    """取并验签升级清单。返回 (manifest, 错误原因)；任何失败都 fail closed。

    刻意不再读 /api/client_latest：那个接口会同时给出文件和它的 sha256，
    两者来自同一台（未鉴权）服务器，只能防传输损坏，防不了替换。
    """
    if not server:
        return None, "未配置中控地址"
    url = server.rstrip("/") + MANIFEST_PATH
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "bapiminer-client/1.0"},
                                     method="GET")
        with _open(req, timeout) as r:
            raw = r.read()
    except Exception as e:  # noqa: BLE001
        return None, "获取签名清单失败：%s" % e
    return parse_signed_manifest(raw)


def client_update_status(server):
    """返回 (need_update, local_sha, latest)。

    latest 恒为 dict：`signed=True` 表示来自验签清单；失败时带 ok=False + error，
    调用方可以把原因直接显示给用户（不再静默当成「已是最新」）。
    升级条件：签名版本严格高于本机版本，且 sha256 不同（防重放旧清单做降级）。
    """
    local = ""
    if EXE_PATH and os.path.isfile(EXE_PATH):
        try:
            local = exe_sha256(EXE_PATH)
        except OSError:
            local = ""

    manifest, err = fetch_signed_manifest(server)
    if manifest is None:
        return False, local, {"ok": False, "error": err}

    entry = dict(manifest.get("client") or {})
    ver = str(entry.get("version") or "")
    sha = str(entry.get("sha256") or "").lower()
    if len(sha) != 64:
        return False, local, {"ok": False, "error": "清单里的客户端 sha256 非法"}

    name = entry.get("file") or "BaPiMiner.exe"
    latest = {
        "ok": True, "ready": True, "signed": True,
        "version": ver, "sha256": sha, "size": entry.get("size") or 0,
        "name": name, "url": "/download/" + name,
        "notes": manifest.get("notes") or "",
        "issued_at": manifest.get("issued_at") or 0,
    }
    if not EXE_PATH or not os.path.isfile(EXE_PATH):
        latest["error"] = "当前为源码运行模式，不执行自更新"
        return False, local, latest
    if not _ver_gt(ver, CLIENT_VERSION):
        return False, local, latest
    return sha != local, local, latest


def _update_lock_acquire():
    """升级互斥：进程内锁 + 跨进程标记文件（O_EXCL）。

    中控命令升级与自动检查可能同时触发 apply_client_update，两个替换脚本
    并发 move 会把 exe/bak/.new 状态搞乱，新 exe 启动时报
    Failed to load Python DLL（SINYEBIM/dutyangbim 均实发）。返回 True=拿到锁。
    """
    if not _UPDATE_THREAD_LOCK.acquire(False):
        return False
    try:
        # 清理超过 300 秒的陈旧锁（上次升级中断残留）
        try:
            if os.path.exists(_UPDATE_LOCK_FILE) and \
                    time.time() - os.path.getmtime(_UPDATE_LOCK_FILE) > 300:
                os.remove(_UPDATE_LOCK_FILE)
        except OSError:
            pass
        try:
            fd = os.open(_UPDATE_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except OSError:
            _UPDATE_THREAD_LOCK.release()
            return False
    except Exception:  # noqa: BLE001
        return False


def _update_lock_release():
    try:
        os.remove(_UPDATE_LOCK_FILE)
    except OSError:
        pass
    try:
        _UPDATE_THREAD_LOCK.release()
    except Exception:  # noqa: BLE001
        pass


def _updater_bat(target, old_pid=0):
    """生成替换脚本（纯 ASCII）：旧 exe 改名成功 = 进程已退出 = 文件已解锁。

    注意：Windows 允许对「正在运行」的 exe 改名，move 成功不代表旧进程已死。
    必须等旧 PID 真正消失后再 start 新版，否则新实例会撞上旧进程还持有的
    单实例互斥锁（Local\\BaPiMinerClient），被当成重复实例直接退出，
    表现为「升级成功但程序没再打开」。
    """
    name = os.path.basename(target)
    # 睡眠用 ping 而不是 timeout：bat 的 stdin 被重定向（DEVNULL）时 timeout
    # 行为不可靠（实测卡死过一次，导致升级后新 exe 永远没被拉起）。
    # 两个等待循环都设上限（60 秒），到点照样继续，绝不无限卡死。
    lines = [
        "@echo off",
        'cd /d "%~dp0"',
        "set /a n=0",
        ":wait",
        'move /y "%s" "%s.bak" >nul 2>&1' % (name, name),
        "if errorlevel 1 (",
        "  ping -n 2 127.0.0.1 >nul",
        "  set /a n+=1",
        "  if %n% LSS 60 goto wait",
        ")",
        'move /y "%s.new" "%s" >nul 2>&1' % (name, name),
        "if errorlevel 1 (",
        '  move /y "%s.bak" "%s" >nul 2>&1' % (name, name),
        '  start "" "%s" --update-failed' % name,
        '  del "%~f0"',
        "  exit /b 1",
        ")",
    ]
    if old_pid:
        # 等旧进程真正退出（最多约 60 秒），再拉起新版；到点强行走，
        # 万一旧进程还活着，新实例最多被单实例锁拦一下，好过永远卡死
        lines += [
            "set /a m=0",
            ":waitpid",
            'tasklist /FI "PID eq %d" 2>nul | find /I "BaPiMiner" >nul' % old_pid,
            "if not errorlevel 1 (",
            "  ping -n 2 127.0.0.1 >nul",
            "  set /a m+=1",
            "  if %m% LSS 60 goto waitpid",
            ")",
        ]
    lines += [
        'start "" "%s"' % name,
        "set /a k=0",
        ":chknew",
        "ping -n 3 127.0.0.1 >nul",
        'tasklist /FI "IMAGENAME eq %s" 2>nul | find /I "BaPiMiner" >nul' % name,
        "if not errorlevel 1 goto upok",
        "set /a k+=1",
        "if %k% LSS 6 goto chknew",
        # 新版本约 18 秒内没能常驻（如 Failed to load Python DLL / 被安全软件拦截）
        # → 自动回滚旧版再拉起，保证矿机不掉线
        'move /y "%s" "%s.bad" >nul 2>&1' % (name, name),
        'move /y "%s.bak" "%s" >nul 2>&1' % (name, name),
        'start "" "%s"' % name,
        ":upok",
        'del "%~f0"',
    ]
    p = os.path.join(BASE, UPDATE_BAT)
    with open(p, "w", encoding="ascii", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")
    return p


def apply_client_update(server, latest, emit=None, before_exit=None):
    """下载 -> 校验 -> 落地 -> 拉起替换脚本。成功返回 (True, 说明)，此时调用方应尽快退出。"""
    def log(m):
        if emit:
            try:
                emit(event="log", msg=m)
            except Exception:  # noqa: BLE001
                pass

    if not _update_lock_acquire():
        return False, "已有升级任务在执行，跳过本次重复触发"
    if not EXE_PATH:
        _update_lock_release()
        return False, "当前为源码运行模式，不执行自更新"
    if not latest or not latest.get("sha256"):
        _update_lock_release()
        return False, (latest or {}).get("error") or "没有可用的新版本信息"
    # 只认验签清单；未签名条目一律拒绝（防止有人用旧接口把 exe 换掉）
    if not latest.get("signed"):
        _update_lock_release()
        return False, "升级包未经签名，拒绝安装"
    if not _ver_gt(latest.get("version") or "", CLIENT_VERSION):
        _update_lock_release()
        return False, ("签名版本 %s 不高于当前 v%s，拒绝降级"
                       % (latest.get("version") or "?", CLIENT_VERSION))
    target = EXE_PATH
    # part 文件名带 PID：避免两个升级流程并发写同一临时文件互相毁内容
    part = "%s.new.part.%d" % (target, os.getpid())
    url = server.rstrip("/") + (latest.get("url") or "/download/BaPiMiner.exe")
    try:
        n = http_download(url, part, timeout=900)
    except Exception as e:  # noqa: BLE001
        _silent_remove(part)
        _update_lock_release()
        return False, "下载失败：%s" % e
    try:
        got = exe_sha256(part)
    except OSError as e:
        _silent_remove(part)
        _update_lock_release()
        return False, "读取下载文件失败：%s" % e
    if got != latest["sha256"]:
        _silent_remove(part)
        _update_lock_release()
        return False, "校验不一致（收到 %d 字节，期望 %s…）" % (n, latest["sha256"][:12])
    try:
        os.replace(part, target + ".new.exe")
    except OSError as e:
        _silent_remove(part)
        _update_lock_release()
        return False, "落地新版本失败：%s" % e
    log("🔄 新版本 %s 校验通过，正在替换并重启…" % (latest.get("version") or ""))
    if before_exit:
        try:
            if before_exit() is False:
                _update_lock_release()
                return False, "矿工进程未能结束，已取消客户端替换"
        except Exception as e:  # noqa: BLE001
            _update_lock_release()
            return False, "停止矿工失败，已取消客户端替换：%s" % e
    try:
        # 自替换（v1.11.2.5 起）：不再用 bat 在磁盘上倒腾文件——那个机制的
        # 「start 一个刚被换入的 exe」环节反复触发 Failed to load Python DLL。
        # 现在先直接启动新 exe（文件是刚校验过的完整体，启动即证明可用），
        # 由它在新进程里等旧进程退出后把自己改名到位再拉起正式版。
        popen_hidden([target + ".new.exe", "--self-replace", target],
                     cwd=BASE, pipe_out=False, detached=False)
    except Exception as e:  # noqa: BLE001
        _update_lock_release()
        return False, "启动新版本失败：%s" % e
    # UI 窗口/托盘是独立进程资源，os._exit 带不走，立即收掉（新实例会重开）
    try:
        if _UI_TEARDOWN:
            _UI_TEARDOWN()
    except Exception:  # noqa: BLE001
        pass
    # 成功路径刻意不释放锁：替换由新进程接管，锁文件由新进程启动时清理，
    # 防止等待期间又触发一次升级。
    return True, "正在重启到 %s" % (latest.get("version") or "新版本")


def start_update_watcher(get_cfg, emit=None, stop_miner=None, update_client=None):
    """后台看门狗：启动 40 秒查一次版本，之后每 6 小时一次；有新版就静默替换重启。"""
    def loop():
        time.sleep(40)
        while True:
            try:
                cfg = get_cfg() or {}
                if cfg.get("auto_update", True) and cfg.get("server"):
                    need, _local, latest = client_update_status(cfg["server"])
                    if need:
                        if emit:
                            emit(event="log", msg="发现新版本客户端 %s，开始静默升级…"
                                 % (latest.get("version") or ""))
                        if update_client:
                            ok, note = update_client(cfg["server"], latest, emit=emit)
                        else:
                            ok, note = apply_client_update(cfg["server"], latest,
                                                           emit=emit, before_exit=stop_miner)
                        if emit:
                            emit(event="log", msg=("✅ " if ok else "⚠ 升级跳过：") + note)
                        if ok:
                            if emit:
                                try:
                                    emit(event="log", msg="✅ 升级完成，即将重启到新版本")
                                except Exception:  # noqa: BLE001
                                    pass
                            log_write("自动升级 %s 完成，3 秒后退出交由替换脚本重启"
                                      % (latest.get("version") or ""))
                            time.sleep(3)
                            os._exit(0)   # 替换脚本已在等本进程退出
                    elif emit and not latest.get("ok"):
                        # 清单缺失/验签失败是「全群静默停更」最常见的原因，必须让人看见
                        emit(event="log", msg="⚠ 升级检查未通过：%s" % latest.get("error"))
            except Exception as e:  # noqa: BLE001
                msg = "自动升级检查异常：%s" % e
                log_write(msg)
                if emit:
                    emit(event="log", msg=msg)
            time.sleep(6 * 3600)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


# ---- 内核版本落地：{kernel_key: {version, file, ts}}
KERNEL_VER_FILE = ".bapiminer_kernel.json"


def kernel_versions(kernel_dir):
    if not kernel_dir:
        return {}
    try:
        with open(os.path.join(kernel_dir, KERNEL_VER_FILE), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def kernel_local_version(kernel_key, kernel_dir):
    return str((kernel_versions(kernel_dir).get(kernel_key) or {}).get("version") or "")


def save_kernel_version(kernel_key, kernel_dir, version, file_name=""):
    d = kernel_versions(kernel_dir)
    d[kernel_key] = {"version": version or "", "file": file_name or "", "ts": time.time()}
    try:
        os.makedirs(kernel_dir, exist_ok=True)
        with open(os.path.join(kernel_dir, KERNEL_VER_FILE), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except OSError:
        pass
    return version or ""


def kernel_installed(kernel_key, kernel_dir):
    """(是否已装, 版本号, exe 路径)。"""
    k = KERNELS.get(kernel_key) or {}
    exe = (os.path.join(kernel_dir_for(kernel_key, kernel_dir), k.get("exe") or "")
           if kernel_dir else "")
    ok = bool(exe and os.path.isfile(exe))
    return ok, kernel_local_version(kernel_key, kernel_dir), exe


def extract_kernel_zip(zpath, kernel_dir, exe_name, dest_dir=None):
    """解压内核 zip 到「该内核自己的目录」（自动剥掉官方压缩包的顶层目录）。

    dest_dir 缺省 = kernel_dir（旧行为，会把不同内核的文件混在一起）。
    现在必须传内核专属子目录：WildRig 等内核带加壳自校验，同一目录里
    混入别的内核文件会被判定为「文件被篡改」而拒绝运行。
    成功返回 None，失败返回错误文案。
    """
    import shutil
    import tempfile
    import zipfile
    target_dir = dest_dir or kernel_dir
    exe_l = exe_name.lower()
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as e:
        return "\u65e0\u6cd5\u521b\u5efa\u5185\u6838\u76ee\u5f55: %s" % e
    tmp = tempfile.mkdtemp(dir=target_dir)
    try:
        with zipfile.ZipFile(zpath) as z:
            z.extractall(tmp)
        src_root = None
        for root, _dirs, files in os.walk(tmp):
            if exe_l in (f.lower() for f in files):
                src_root = root
                break
        if not src_root:
            return "\u538b\u7f29\u5305\u91cc\u627e\u4e0d\u5230 %s" % exe_name
        for f in os.listdir(src_root):
            src = os.path.join(src_root, f)
            dst = os.path.join(target_dir, f)
            # Windows 上目标文件可能仍被上个矿工进程占用（WinError 32）：
            # 退避重试几次，别让整次升级白做。
            for attempt in range(4):
                try:
                    if os.path.isdir(src):
                        import shutil as _sh
                        _sh.copytree(src, dst, dirs_exist_ok=True)
                    else:
                        import shutil as _sh
                        _sh.copy2(src, dst)
                    break
                except OSError as e:
                    if getattr(e, "winerror", None) != 32 or attempt == 3:
                        raise
                    time.sleep(1.5)
        return None
    except Exception as e:  # noqa: BLE001
        return "\u89e3\u538b\u5931\u8d25: %s" % e
    finally:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)


def ensure_kernel(kernel_key, kernel_dir, server, token, emit=None, rig_name="",
                  force=False, manifest=None, cfg=None, _retried=False):
    """确保 kernel_dir 里有所选内核；force=True 时强制拉取中控最新版并覆盖。

    返回 (错误信息或 None, 当前版本号)。

    下载内容必须与**签名清单**里的 sha256 一致才解压；清单缺失/未签该内核/
    哈希不符一律拒绝。这是为了防止「中控这台机器被拿下 = 全机群拿到任意 exe」。
    force 时先重命名正在运行的 exe（Windows 允许改名运行中的 exe），再解压覆盖，
    覆盖完成才写版本号，避免「看起来更新了其实还是旧内核」。
    """
    k = KERNELS.get(kernel_key)
    if not k:
        return "未知内核: %s" % kernel_key, ""
    if not kernel_dir:
        return "请先选择内核目录", ""
    kdir = kernel_dir_for(kernel_key, kernel_dir)
    exe_path = os.path.join(kdir, k["exe"])
    cur_ver = kernel_local_version(kernel_key, kernel_dir)
    if os.path.isfile(exe_path) and not force:
        return None, cur_ver
    if not server or not token:
        if os.path.isfile(exe_path):
            return None, cur_ver
        return "缺少 %s，且未配置中控无法自动下载" % k["exe"], ""
    # 内核 key 必须来自 KERNELS 的显式映射。
    # 原来这里是 `k.get("key") or ("srbminer" if ... else "bzminer")` 的猜测兜底 ——
    # 新增内核若漏写 key，会静默去下载别的内核（用户看到的是「没升级」）。
    # 宁可显式报错，也不要下载错内核。
    key = k.get("key")
    if not key:
        return "内核 %s 缺少 key 映射（中控下载配置有误）" % kernel_key, ""

    # ---- 先拿到「发布者签过名的」目标版本与哈希，再决定要不要下载 ----
    if manifest is None:
        manifest, merr = fetch_signed_manifest(server)
        if manifest is None:
            return ("无法取得升级清单（%s）。\n"
                    "为防投毒，没有签名清单时不会安装内核；"
                    "请联系发布者签发 signed_manifest.json 后重试。" % merr), cur_ver
    entry = (manifest.get("kernels") or {}).get(key)
    if not isinstance(entry, dict) or len(str(entry.get("sha256") or "")) != 64:
        return ("内核 %s 不在签名清单里（发布者还没签发这个版本），已拒绝安装。\n"
                "解决：发布者执行 tools/sign_manifest.py sign 更新 signed_manifest.json"
                % kernel_key), cur_ver
    want_sha = str(entry.get("sha256")).lower()
    want_ver = str(entry.get("version") or "")
    want_file = str(entry.get("file") or "")
    want_size = int(entry.get("size") or 0)
    backed_up = False

    def restore_previous(error):
        if backed_up:
            try:
                os.replace(exe_path + ".old", exe_path)
            except OSError as restore_error:
                return "%s；恢复旧内核失败：%s" % (error, restore_error)
        return error

    try:
        os.makedirs(kdir, exist_ok=True)
        url = server.rstrip("/") + "/api/kernel_dl?kernel=" + key
        if rig_name:
            url += "&rig=" + urllib.parse.quote(rig_name)
        if force:
            url += "&t=%d" % int(time.time())      # 绕过任何中间层缓存
        if emit:
            emit(event="log", msg="⬇ 正在从中控获取 %s%s ..." % (
                k.get("label") or kernel_key, " 最新版" if force else ""))
        # ★ 全程内存处理：先读进内存、按清单哈希校验，再从 BytesIO 解压。
        #   有现场机器只要创建 zip 临时文件就 [Errno 22]（H:\ 与 %TEMP% 都一样，
        #   疑似安全软件/文件系统策略），落地临时文件这条路永远走不通。
        raw = None
        last_err = None
        for _attempt in range(3):
            try:
                raw = http_get_bytes(url, headers={"X-Rig-Token": token})
                break
            except Exception as e:  # noqa: BLE001  IncompleteRead / 超时 / 连接重置
                last_err = e
                if emit:
                    emit(event="log", msg="⚠ 内核下载中断（第 %d 次）：%s，重试中…"
                         % (_attempt + 1, str(e)[:80]))
                time.sleep(2 + _attempt * 3)
        if raw is None:
            return "内核包下载失败：%s" % str(last_err)[:120], cur_ver
        size = len(raw)
        got_sha = hashlib.sha256(raw).hexdigest()
        if got_sha != want_sha:
            return ("内核包与签名清单不一致（收到 %s…，应为 %s…），已丢弃。\n"
                    "可能是中控缓存的 zip 与清单不同步，或下载链路被替换。"
                    % (got_sha[:12], want_sha[:12])), cur_ver
        if want_size and size != want_size:
            return ("内核包大小与清单不符（收到 %d，应为 %d 字节），已丢弃。"
                    % (size, want_size)), cur_ver
        if emit:
            emit(event="log", msg="⬇ 下载完成 %.1f MB（签名校验通过），解压中..." % (
                size / 1048576.0))
        if force and want_ver and want_ver == cur_ver and os.path.isfile(exe_path):
            if emit:
                emit(event="log", msg="✓ 已是最新版本 %s，无需覆盖" % cur_ver)
            return None, cur_ver
        if force and os.path.isfile(exe_path):
            try:
                os.replace(exe_path, exe_path + ".old")   # 允许改名运行中的 exe
                backed_up = True
            except OSError as e:
                return "无法备份旧内核，已取消覆盖：%s" % e, cur_ver
        err = extract_kernel_zip(io.BytesIO(raw), kernel_dir, k["exe"], dest_dir=kdir)
        if err:
            return restore_previous(err), cur_ver
        if not os.path.isfile(exe_path):
            return restore_previous("下载解压后仍缺少 %s" % k["exe"]), cur_ver
        # 保留 <exe>.old：新内核若起不来，引擎会自动回滚到它（见 _run 的熔断分支）。
        # 下次升级时会被新的 .old 覆盖，不需要额外清理。
        # 版本号取签名清单里的，不取响应头
        save_kernel_version(kernel_key, kernel_dir, want_ver, want_file)
        if emit:
            emit(event="log", msg="✓ 内核已就绪%s" % (
                ("（%s → %s）" % (cur_ver or "未记录", want_ver)) if want_ver else ""))
        return None, want_ver or cur_ver
    except Exception as e:  # noqa: BLE001
        msg = restore_previous(str(e))
        if "401" in msg or "Unauthorized" in msg:
            # 内核下载也要自愈：换新接入码后立刻重试一次，
            # 否则会卡在「401 → 重试 → 401」的死循环里（实测每秒一次刷屏）
            if cfg is not None and not _retried:
                try:
                    name, token = heal_rig_identity(cfg)
                    if emit:
                        emit(event="log", msg="↻ 接入码被拒，已自动换新身份重试（%s）" % name)
                    return ensure_kernel(kernel_key, kernel_dir, server, token,
                                         emit=emit, rig_name=name, force=force,
                                         manifest=manifest, cfg=cfg, _retried=True)
                except Exception as e2:  # noqa: BLE001
                    log_write("内核下载 401 自愈失败: %s" % e2)
            msg = ("本机接入码被中控拒绝（常见于重装系统、更换客户端目录或新旧版本并存）。"
                   "客户端已自动尝试恢复；若仍失败，可在中控该矿机卡片点『🔑 重置接入码』")
        elif "502" in msg or "Bad Gateway" in msg or "timed out" in msg \
                or "TimeoutError" in msg or "URLError" in msg or "getaddrinfo failed" in msg:
            msg = "中控无法连接（NAS 可能离线/重启中，或网络波动），恢复后会自动重试"
        return "自动下载内核失败: %s" % msg, cur_ver


def fetch_kernel_catalog(server, token, timeout=20):
    """向中控要最新内核版本表（矿机端连不上 GitHub，靠中控代查）。失败返回 {}。

    注意：这是**展示用**数据，不代表可安装 —— 能否安装以签名清单为准。
    这里把每个条目标上 signed / signed_version，免得 UI 显示「最新 vX」但点更新
    才被拒绝。
    """
    if not server:
        return {}
    try:
        d = http_json(server.rstrip("/") + "/api/kernel_catalog", timeout=timeout,
                      headers={"X-Rig-Token": token or ""})
        catalog = d.get("catalog") or {}
    except Exception:  # noqa: BLE001
        return {}
    manifest, _err = fetch_signed_manifest(server, timeout=min(timeout, 12))
    signed = (manifest or {}).get("kernels") or {}
    for name, meta in catalog.items():
        if not isinstance(meta, dict):
            continue
        entry = signed.get(name) or {}
        meta["signed"] = bool(entry) and (
            str(entry.get("sha256") or "").lower() == str(meta.get("sha256") or "").lower())
        meta["signed_version"] = str(entry.get("version") or "")
    return catalog


def refresh_rates(server="", token="", rig=""):
    """向中控拉收益口径（全网均价 USDT/TH/s/天 + 实时汇率 + 本机矿池钱包）。10 分钟缓存。

    与看板完全同源：vminers.com PRL 实测榜加权均价 × 实时 USDT/CNY 汇率。
    """
    if time.time() - _rate_cache["ts"] < 600:
        return
    if not server or not token:
        return
    try:
        url = (server.rstrip("/") + "/api/income_meta?rig="
               + urllib.parse.quote(rig or socket.gethostname().lower()))
        d = http_json(url, timeout=12, headers={"X-Rig-Token": token})
        if d.get("ok"):
            _rate_cache["rate"] = float(d.get("rate_avg_usdt") or 0)
            _rate_cache["cny"] = float(d.get("cny_rate") or 0)
            _rate_cache["wallet"] = d.get("wallet") or None
            _rate_cache["src"] = (d.get("source") or "").strip()
            _rate_cache["ts"] = time.time()
    except Exception:  # noqa: BLE001
        _rate_cache["ts"] = time.time() - 540   # 1 分钟后重试


def income_rates(server="", token="", rig=""):
    refresh_rates(server, token, rig)
    return _rate_cache.get("rate") or 0.0, _rate_cache.get("cny") or 0.0


def estimate_income(model, ths, server="", token="", rig=""):
    """日收益估算 = 实测总算力 × 全网均价(USDT/TH/s/天) × 实时汇率。

    与显卡型号无关（同币种每 TH/s 收益基本一致），型号仅用于展示参考。
    """
    rate, cny = income_rates(server, token, rig)
    if rate and cny:
        return round(ths * rate * cny, 2)
    return None


# ---------------------------------------------------------------- 界面快照

def metrics_from_stats(st):
    """把引擎 stats 快照格式化成 UI 的 metrics 事件。

    实时推送（handle_event）与 boot 全量快照共用这一份，
    保证「窗口重开后第一屏」和「运行中刷新的那一屏」格式完全一致。

    为什么 boot 必须带它：窗口关掉再打开时，新页面的 poll 游标从**当前**开始，
    历史推送已经过去、也不会重放；而引擎每 10 秒才 emit 一次 stats。
    少了这份快照，重开窗口后算力/份额/温度会空白最长 10 秒才跳出来。
    """
    st = st or {}
    gpus = st.get("gpus") or []
    inc = st.get("income")
    up = st.get("uptime") or 0
    total_ths = float(st.get("ths") or 0)
    gpu_sum = sum(float(g.get("ths") or 0) for g in gpus)
    # 若多卡合计与总算力严重对不上（如 BzMiner 单卡索引错位把 3080 Ti 标成 0.1 TH/s），
    # 或内核不回报单卡算力（合计为 0），显示「—」避免误导成显卡停挖/丢卡。
    rates_missing = len(gpus) >= 2 and total_ths > 0 and gpu_sum <= 0
    rates_mismatch = (
        len(gpus) >= 2 and total_ths > 0 and gpu_sum > 0
        and abs(total_ths - gpu_sum) > max(10.0, total_ths * 0.20)
    )
    gpu_text = "   ·   ".join(
        "%s   %s   %.0f°C   %.0fW" % (
            (g.get("model") or "GPU").replace("NVIDIA GeForce ", ""),
            "—" if (rates_missing or rates_mismatch) else ("%.1f TH/s" % (g.get("ths") or 0)),
            g.get("temp") or 0, g.get("power") or 0)
        for g in gpus) if gpus else ("未检测到 NVIDIA GPU"
                                     + ("（%s）" % GPU_DIAG if GPU_DIAG else ""))
    if gpus and rates_mismatch:
        gpu_text += "   ·   (单卡算力待校准)"
    if gpus and GPU_DIAG:
        gpu_text += "   ·   ⚠ " + GPU_DIAG
    return {
        "t": "metrics",
        "ths": "%.1f" % (st.get("ths") or 0),
        "acc": "%d / %d" % (st.get("accepted") or 0, st.get("rejected") or 0),
        "gpu": ("%.0f°C / %.0f%%" % (
            max((g.get("temp") or 0) for g in gpus),
            max((g.get("fan") or 0) for g in gpus))) if gpus else "—",
        "income": ("¥%.0f" % inc) if inc else "—",
        "gpu_text": gpu_text,
        "uptime": "%d:%02d:%02d" % (up // 3600, up % 3600 // 60, up % 60) if up else "—",
    }


# ---------------------------------------------------------------- 挖矿引擎

class MiningEngine:
    """矿工进程守护 + 统计采集 + 群控上报。GUI 通过 queue 拿状态。"""

    def __init__(self, cfg, ui_queue):
        self.cfg = dict(cfg)
        self.q = ui_queue
        self.proc = None
        self._proc_lock = threading.RLock()  # 终止、启动和维护标志使用同一把锁
        self._lifecycle_lock = threading.RLock()
        self._maintenance_lock = threading.Lock()
        self._maintenance = threading.Event()
        self.stop_flag = threading.Event()
        self.state = "stopped"       # stopped/starting/running/error
        self.paused = False          # 游戏模式：检测到游戏进程，暂停挖矿让卡
        self.game_proc = None        # 当前检测到的游戏进程名
        self.remote_stop = False     # 中控远程停止（start_miner 前不自动恢复）
        self.conflicts = []          # 本机检测到的其他挖矿程序 / 重复实例
        self.kernel_ver = ""         # 当前内核版本（由 ensure_kernel 写入）
        self._cfg_ver = 0            # 配置版本号：中控改配置时 +1，主循环据此重建启动命令
        self.persist = None          # 配置落盘回调（GUI 注入；测试环境可为 None）
        self.on_server = None        # 中控地址变更回调（set_server 命令用）
        self._threads = []
        self._run_thread = None
        self._poll_thread = None
        self._stop_thread = None
        self._run_requested = False
        self._restart_generation = 0
        self.starts = 0
        self.stats = {"ths": 0.0, "accepted": 0, "rejected": 0, "uptime": None,
                      "income": None, "income_rate": 0.0, "income_cny": 0.0, "wallet": None,
                      "gpus": [], "miner_alive": False, "error": None}

    def emit(self, **kw):
        self.q.put(kw)

    def _persist_cfg(self):
        """把运行中的配置变更落盘（本地 GUI 与下次启动都读这份；未注入回调则跳过）。"""
        cb = getattr(self, "persist", None)
        if not cb:
            return
        try:
            cb()
        except Exception as e:  # noqa: BLE001
            log_write("配置落盘失败: %s" % e)

    def _heal_identity(self, gap=90.0):
        """401 自愈（委托模块级 heal_rig_identity，这里只补 UI 回调）。"""
        now = time.time()
        if now - getattr(self, "_heal_ts", 0.0) < gap:
            return False
        self._heal_ts = now
        name, token = heal_rig_identity(self.cfg)
        self.cfg["rig_name"], self.cfg["token"] = name, token
        cb = getattr(self, "on_identity", None)
        try:
            if cb:
                cb(name, token)          # GUI 注入：同步状态仓 + 落盘
            else:
                save_config(self.cfg)
        except Exception as e:  # noqa: BLE001
            log_write("身份自愈落盘失败: %s" % e)
        self.emit(event="log",
                  msg="↻ 接入码被中控拒绝，已自动重新注册本机身份：%s（无需手动重置）" % name)
        return True
    def start(self, cfg):
        """开始一次挖矿会话；旧会话未收尾或维护中时拒绝重复启动。"""
        with self._lifecycle_lock:
            if self._maintenance.is_set():
                return False
            if self._stop_thread and self._stop_thread.is_alive():
                return False
            if self.supervisor_alive() and not self.stop_flag.is_set():
                return False
            # 不清除仍被旧线程使用的退出信号，否则旧监督线程会重新启动矿工。
            if self.stop_flag.is_set() and any(t.is_alive() for t in self._threads):
                return False
            with self._proc_lock:
                if self._maintenance.is_set():
                    return False
                if not self._kill(wait=2):
                    self.state = "error"
                    return False
                self.cfg = dict(cfg)
                self._cfg_ver += 1
                self.stop_flag.clear()
                self.remote_stop = False
                self._run_requested = True
                self._fast_fails = 0
                self._restart_generation += 1
                self.state = "starting"
            self._ensure_threads()
            return True

    def supervisor_alive(self):
        return bool(self._run_thread and self._run_thread.is_alive())

    def _ensure_threads(self):
        """调用者持有生命周期锁；轮询线程的存活不能代替监督线程。"""
        if not self.supervisor_alive():
            self._run_thread = threading.Thread(target=self._supervise, daemon=True,
                                                name="miner-supervisor")
            self._run_thread.start()
        if not self._poll_thread or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(target=self._poll_cmds, daemon=True,
                                                 name="miner-commands")
            self._poll_thread.start()
        self._threads = [self._run_thread, self._poll_thread]

    def _supervise(self):
        while True:
            with self._lifecycle_lock:
                generation = self._restart_generation
            try:
                self._run()
            except Exception as e:  # noqa: BLE001
                self.state = "error"
                log_write("监督线程异常: %s" % e)
                self.emit(event="error", msg="挖矿引擎异常：%s" % e)
            with self._lifecycle_lock:
                # 恢复请求可能恰好落在旧线程返回之前，必须在退出交接处再检查。
                if (generation == self._restart_generation or self.stop_flag.is_set()
                        or not self._run_requested or self.remote_stop):
                    self._run_thread = None
                    return

    def stop(self):
        """用户点停止 / 托盘停止：立刻结束矿工，不必等引擎下一轮循环。"""
        with self._lifecycle_lock:
            self._run_requested = False
            self.stop_flag.set()
            if not self._stop_thread or not self._stop_thread.is_alive():
                self._stop_thread = threading.Thread(target=self._stop_process,
                                                      daemon=True, name="miner-stop")
                self._stop_thread.start()

    def _stop_process(self):
        if not self._kill(wait=2):
            self.state = "error"
            self.emit(event="error", msg="矿工进程未能结束，请重试停止")

    def _poll_cmds(self):
        """轮询中控命令队列（30 秒一轮），支持远程游戏模式开关 / 停止启动矿工 /
        更换矿池(set_pool) / 切换内核(set_kernel) / 内核与客户端自更新。"""
        while not self.stop_flag.wait(30):
            if not (self.cfg.get("server") and self.cfg.get("token")):
                continue
            try:
                from urllib.parse import quote
                d = http_json(
                    self.cfg["server"].rstrip("/") + "/api/poll?name="
                    + quote(self.cfg.get("rig_name") or socket.gethostname().lower()),
                    timeout=10, headers={"X-Rig-Token": self.cfg["token"]})
                for c in d.get("commands") or []:
                    arg = c.get("arg")
                    if isinstance(arg, str):       # 中控库里存的是 JSON 字符串
                        try:
                            arg = json.loads(arg)
                        except ValueError:
                            arg = {}
                    ok, note = self._handle_cmd(c.get("cmd") or "", arg or {})
                    self.emit(event="log", msg="收到中控命令 %s：%s" % (c.get("cmd"), note))
                    try:
                        http_json(self.cfg["server"].rstrip("/") + "/api/cmd_result",
                                  timeout=10, method="POST",
                                  headers={"X-Rig-Token": self.cfg["token"]},
                                  payload={"rig": self.cfg.get("rig_name"),
                                           "id": c.get("id"), "ok": ok, "result": note})
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001
                pass

    def _handle_cmd(self, cmd, arg=None):
        """执行中控命令，返回 (ok, 备注)。arg 为命令自带参数（JSON 对象）。"""
        arg = arg or {}
        if cmd == "set_server":
            url = str(arg.get("server") or "").strip().rstrip("/")
            if not (url.startswith("http://") or url.startswith("https://")):
                return False, "中控地址必须以 http:// 或 https:// 开头"
            self.cfg["server"] = url
            cb = getattr(self, "on_server", None)
            try:
                if cb:
                    cb(url)             # GUI 注入：同步状态仓 + 落盘
                else:
                    save_config(self.cfg)
            except Exception as e:  # noqa: BLE001
                log_write("中控地址落盘失败: %s" % e)
            self.emit(event="log", msg="中控地址已切换为 %s（中控下发）" % url)
            return True, "中控地址已切换为 %s" % url
        if cmd == "gamemode_off":
            self.cfg["gamemode"] = False
            if self.paused:
                self.paused = False
                self.emit(event="log", msg="游戏模式已由中控关闭，恢复挖矿")
            self.emit(event="gamemode", enabled=False)
            return True, "游戏模式已关闭"
        if cmd == "gamemode_on":
            self.cfg["gamemode"] = True
            self.emit(event="gamemode", enabled=True)
            return True, "游戏模式已开启"
        if cmd == "stop_miner":
            with self._proc_lock:
                self.remote_stop = True
            if not self._kill():
                return False, "矿工进程未能结束，请重试停止"
            self.emit(event="log", msg="中控远程停止挖矿")
            return True, "已停止矿工"
        if cmd == "start_miner":
            if not self.revive("中控远程启动"):
                return False, "暂未恢复：客户端已停止、正在维护或旧进程尚未退出"
            self.emit(event="log", msg="中控远程启动挖矿")
            return True, "已恢复矿工"
        if cmd == "update_kernel":
            return self.install_kernel(self.cfg["kernel"], force=True)
        if cmd == "update_client":
            srv = self.cfg.get("server") or ""
            need, _local, latest = client_update_status(srv)
            if not latest.get("ok"):
                return False, latest.get("error") or "拿不到可用的升级清单"
            if not need:
                return True, "客户端已是最新（v%s，签名版本 v%s）" % (
                    CLIENT_VERSION, latest.get("version") or "?")
            ok, note = self.update_client(srv, latest, emit=self.emit)
            if ok:
                # 先让调用方把回执发出去，再退出，替换脚本会拉起新版本
                threading.Thread(
                    target=lambda: (time.sleep(3), os._exit(0)), daemon=True).start()
            return ok, note
        if cmd == "set_pool":
            # 更换矿池：已关闭自定义矿池，仅允许内置官方节点；加锁停旧矿工后落盘重启
            url = str(arg.get("pool_url") or "").strip()
            if not valid_pool_url(url):
                return False, "矿池地址格式应为 stratum+tcp://主机:端口"
            if not is_official_pool_url(url):
                return False, "已关闭自定义矿池，仅允许内置官方矿池节点"
            url = url.lower()
            with self._proc_lock:
                if url == (self.cfg.get("pool_url") or "").strip().lower():
                    return True, "矿池未变化（%s）" % pool_display(url)
                old = pool_display(self.cfg.get("pool_url") or "")
                if not self._kill():
                    return False, "旧矿工进程未能结束，已取消切换矿池"
                self.cfg["pool_url"] = url
                self._persist_cfg()
                self._cfg_ver += 1
            self.emit(event="log", msg="⛏ 中控切换矿池：%s → %s，矿工重启中" % (
                old, pool_display(url)))
            self.emit(event="cfg_sync", pool_url=url)
            return True, "矿池已切换为 %s，矿工重启中（约 1 分钟恢复）" % pool_display(url)
        if cmd == "set_kernel":
            # 切换内核：先确保内核已安装（没有则从中控下载），失败就不动配置
            key = str(arg.get("kernel") or "").strip()
            if key not in KERNELS:
                return False, "未知内核: %s（可用：%s）" % (key, "、".join(KERNELS))
            if key == self.cfg.get("kernel"):
                return True, "已在使用内核 %s" % KERNELS[key]["label"]
            return self.install_kernel(key)
        if cmd == "get_log":
            # 诊断用：默认返回 client.log 尾部；若传 {"miner_api": true, "path": "..."} 则只读抓取
            # 本机内核 API（严格白名单路径 + 自动脱敏钱包/矿池/凭据字段），用于核对多卡 JSON 结构。
            if isinstance(arg, dict) and arg.get("miner_api"):
                k = KERNELS.get(self.cfg.get("kernel")) or {}
                port = int(k.get("api_port") or 0)
                if not port:
                    return False, "当前内核没有本地 API 端口"
                default_path = "api/snapshot" if k.get("api") == "bzminer" else ""
                sub_path = str(arg.get("path") if "path" in arg else default_path).lstrip("/")
                if sub_path not in ("", "api/snapshot", "api/gpus", "2/summary"):
                    return False, "不允许的 API 路径：%s" % sub_path
                url = "http://127.0.0.1:%d/%s" % (port, sub_path)
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "bapiminer-diag/1.0"})
                    with _open(req, 5) as r:
                        raw_obj = json.loads(r.read().decode("utf-8", "replace"))
                    clean_obj = _redact_miner_api(raw_obj)
                    txt = json.dumps(clean_obj, ensure_ascii=False, separators=(",", ":"))
                    return True, ("==== MINER_API %s ====\n%s" % (url, txt))[:5900]
                except Exception as e:  # noqa: BLE001
                    return False, "读取内核 API 失败（%s）：%s" % (url, e)
            try:
                n = 200
                try:
                    n = max(20, min(800, int((arg or {}).get("lines") or 200)))
                except (TypeError, ValueError):
                    pass
                try:
                    st = os.stat(LOG_FILE)
                    meta = "%s | %d 字节 | 修改 %s" % (
                        LOG_FILE, st.st_size,
                        time.strftime("%m-%d %H:%M:%S", time.localtime(st.st_mtime)))
                except OSError:
                    meta = "%s | (文件不存在)" % LOG_FILE
                with open(LOG_FILE, "rb") as f:
                    f.seek(0, 2)
                    size = f.tell()
                    f.seek(max(0, size - 64 * 1024))
                    raw = f.read()
                lines = raw.decode("utf-8", "replace").splitlines()[-n:]
                body = "\n".join(lines)
                return True, ("==== 日志 " + meta + " ====\n" + body)[-6000:]
            except OSError as e:
                return False, "读取日志失败：%s" % e
        if cmd == "restart_miner":
            if not self.revive("中控重启矿工"):
                return False, "暂未重启：客户端已停止、正在维护或旧进程尚未退出"
            return True, "矿工已重启"
        if cmd == "set_display_name":
            # 中控远程改名（R6 / D6）：静默保存，不弹窗打断用户
            disp = str(arg.get("display_name") or "").strip()
            if not disp:
                return False, "显示名为空"
            if len(disp) > 32:
                return False, "显示名最长 32 个字符"
            old = self.cfg.get("display_name") or ""
            if old == disp:
                return True, "显示名未变化（%s）" % disp
            self.cfg["display_name"] = disp
            self._persist_cfg()
            self.emit(event="display_name", display_name=disp)
            # D6：不弹窗，只在日志区留一行
            self.emit(event="log", msg="中控已重命名本机：%s → %s" % (old or "未设置", disp))
            return True, "显示名已更新为 %s" % disp
        return False, "未知命令: %s" % cmd

    def revive(self, why=""):
        """明确的启动/重启命令；本地停止、游戏暂停和维护保护仍然有效。"""
        with self._lifecycle_lock:
            with self._proc_lock:
                if self.stop_flag.is_set() or self._maintenance.is_set():
                    return False
                if not self._kill(wait=3):
                    self.state = "error"
                    return False
                self.remote_stop = False
                self._run_requested = True
                self._fast_fails = 0
                self._restart_generation += 1
                self.state = "running" if self.supervisor_alive() else "starting"
            self._ensure_threads()
            self.emit(event="log", msg="已请求恢复挖矿（%s）" % (why or "手动恢复"))
            return True

    def _finish_maintenance(self):
        with self._lifecycle_lock:
            with self._proc_lock:
                self._maintenance.clear()
                self._fast_fails = 0
                self._restart_generation += 1
            if self._run_requested and not self.stop_flag.is_set() and not self.remote_stop:
                self._ensure_threads()

    def install_kernel(self, key, force=False, settings=None):
        """本地/远程内核操作共用入口：串行替换，成功才切配置，结束后恢复原意图。"""
        if key not in KERNELS:
            return False, "未知内核: %s" % key
        if not self._maintenance_lock.acquire(blocking=False):
            return False, "已有内核或客户端维护任务，请稍后重试"
        entered = False
        try:
            with self._proc_lock:
                if self._maintenance.is_set():
                    return False, "客户端正在替换，请稍后重试"
                self._maintenance.set()
                entered = True
                install_cfg = dict(self.cfg)
                if settings:
                    install_cfg.update({k: settings[k] for k in
                                        ("kernel_dir", "server", "token", "rig_name")
                                        if k in settings})
            if not self._kill(wait=3):
                return False, "旧矿工进程未能结束，已取消内核替换"
            err, version = ensure_kernel(
                key, install_cfg.get("kernel_dir") or "", install_cfg.get("server"),
                install_cfg.get("token"), emit=self.emit,
                rig_name=install_cfg.get("rig_name") or "", force=force, cfg=self.cfg)
            if err:
                return False, "内核操作失败：%s" % err
            with self._proc_lock:
                self.cfg.update(kernel=key, kernel_dir=install_cfg.get("kernel_dir") or "")
                self._cfg_ver += 1
                self.kernel_ver = version or kernel_local_version(key, self.cfg["kernel_dir"])
                self._kernel_swapped_at = time.time() if force else 0
            self._persist_cfg()
            self.emit(event="cfg_sync", kernel=key, kernel_dir=self.cfg["kernel_dir"])
            self.emit(event="kernel", version=self.kernel_ver)
            ver_text = ("v" + self.kernel_ver.lstrip("v")) if self.kernel_ver else "未知"
            return True, "%s 就绪（%s），运行状态按操作前设置恢复" % (
                KERNELS[key]["label"], ver_text)
        except Exception as e:  # noqa: BLE001
            log_write("内核维护异常: %s" % e)
            return False, "内核操作异常：%s" % str(e)[:160]
        finally:
            # 先释放维护互斥锁，新监督线程才可以进行缺失文件检查。
            self._maintenance_lock.release()
            if entered:
                self._finish_maintenance()

    def update_client(self, server, latest, emit=None):
        """下载时保持挖矿，替换前暂停；替换启动失败时恢复之前的运行意图。"""
        if not self._maintenance_lock.acquire(blocking=False):
            return False, "已有内核或客户端维护任务，请稍后重试"
        ok = False
        entered = False

        def before_exit():
            nonlocal entered
            with self._proc_lock:
                self._maintenance.set()
                entered = True
            return self._kill(wait=3)

        try:
            if self._maintenance.is_set():
                return False, "客户端正在替换，请稍后重试"
            ok, note = apply_client_update(server, latest, emit=emit, before_exit=before_exit)
            return ok, note
        finally:
            self._maintenance_lock.release()
            if entered and not ok:
                self._finish_maintenance()

    def _kill(self, wait=10):
        """结束矿工进程树并清场残留内核（幂等、可并发调用）。返回 True 表示确认已无残留。"""
        with self._proc_lock:
            p = self.proc
            pid = getattr(p, "pid", None) if p is not None else None
            # 先在父进程退出前采样后代 PID（如 BzMiner 外壳拉起的 worker 子进程），
            # 防止 parent 先死后 ppid 链断掉导致子进程残留抢卡。
            desc_pids = (_collect_descendant_pids([pid])
                         if (os.name == "nt" and pid and p is not None and p.poll() is None)
                         else set())
            if p is not None:
                if p.poll() is None and pid and os.name == "nt":
                    try:
                        run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
                        p.wait(timeout=min(wait, 3))
                    except Exception:  # noqa: BLE001
                        pass
                if p.poll() is None:
                    try:
                        p.terminate()
                        p.wait(timeout=min(wait, 5))
                    except Exception:  # noqa: BLE001
                        pass
                if p.poll() is None:
                    try:
                        p.kill()
                        p.wait(timeout=3)
                    except Exception:  # noqa: BLE001
                        pass
                if p.poll() is None and pid:
                    try:
                        run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
                        p.wait(timeout=1)
                    except Exception:  # noqa: BLE001
                        pass
            alive = (p.poll() is None) if p is not None else False
            if alive:
                # stdout 由日志泵在 EOF 后关闭，避免在此阻塞于活进程的 readline 锁。
                log_write("内核进程 PID %s 未能结束" % pid)
                return False
            if p is not None:
                self.proc = None
                log_write("内核进程 PID %s 已结束" % pid)
            if os.name == "nt":
                if desc_pids:
                    live_now = {int(x.get("pid") or 0)
                                for x in list_processes_ex(with_path=False)}
                    stray_desc = desc_pids & live_now
                    if stray_desc:
                        _terminate_pids(stray_desc, use_tree=True)
                kill_orphan_kernels(wait=False)
            return True

    def shutdown(self, timeout=12):
        """真正退出程序时调用：停线程 → 杀矿工 → 再确认一次，保证内核不会留在后台。"""
        with self._lifecycle_lock:
            self._run_requested = False
            self.stop_flag.set()
            self.remote_stop = True
        try:
            self._kill(wait=3)
        except Exception:  # noqa: BLE001
            pass
        end = time.time() + timeout
        threads = list(self._threads) + ([self._stop_thread] if self._stop_thread else [])
        for t in threads:
            if t is threading.current_thread():
                continue
            left = end - time.time()
            if left <= 0:
                break
            try:
                t.join(min(left, 3))
            except Exception:  # noqa: BLE001
                pass
        # 引擎线程退出前可能又拉起过一次，收尾再确认
        ok = self._kill(wait=3)
        threads_done = not any(t.is_alive() for t in threads)
        self.state = "stopped" if ok and threads_done else "error"
        return ok and threads_done

    def _start_log_reader(self, proc=None):
        """内核日志泵线程：阻塞式 readline 只发生在这个 daemon 线程里。

        曾经在引擎主循环里直接 readline()——内核输出安静（稳定挖矿时统计表
        间隔拉长）会把主循环无限阻塞：不采集、不上报，中控显示离线而内核
        仍在挖（sinyebim 事故）。泵线程阻塞无害，内核退出时 EOF 自行结束。
        """
        proc = proc or self.proc

        def pump():
            try:
                for raw in iter(proc.stdout.readline, b""):
                    line = raw.decode("utf-8", "replace").rstrip()[:200]
                    if line:
                        self.emit(event="log", msg=line)
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    proc.stdout.close()
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=pump, daemon=True, name="kernel-log").start()

    def _build_command(self):
        return build_cmd(self.cfg["kernel"], self.cfg["kernel_dir"], self.cfg["algo"],
                         self.cfg["pool_url"], self.cfg["wallet"], self.cfg["worker"])

    def _launch_miner(self):
        """最终启动检查和 Popen 必须与终止/维护互斥，不能使用等待前的旧配置。"""
        with self._proc_lock:
            if (self.stop_flag.is_set() or not self._run_requested or self.remote_stop
                    or self.paused or self._maintenance.is_set()):
                return None
            if self.proc is not None and self.proc.poll() is None:
                return None
            exe, args = self._build_command()
            # 启动前强制保证单内核独占显卡：先清掉任何残留/孤儿同族内核进程树
            orphans = kill_orphan_kernels()
            if orphans:
                self.emit(event="log", msg="🧹 启动前已清理残留挖矿内核：%s" % ", ".join(orphans))
            key = self.cfg["kernel"]
            self.kernel_ver = kernel_local_version(key, self.cfg.get("kernel_dir") or "")
            self.emit(event="log", msg="启动: %s %s" % (exe, " ".join(args)))
            self.proc = popen_hidden([exe] + args, cwd=os.path.dirname(exe), pipe_out=True)
            self._start_log_reader(self.proc)
            self._proc_t0 = time.time()
            self._proc_cfg_ver = self._cfg_ver
            self.starts += 1
            self.state = "running"
            self.emit(event="log", msg="矿工已启动 (PID %d)" % self.proc.pid)
            return key

    def _rollback_kernel(self, proc):
        if not self._maintenance_lock.acquire(blocking=False):
            return False
        try:
            with self._proc_lock:
                if (self._maintenance.is_set() or self.proc is not proc
                        or self._cfg_ver != getattr(self, "_proc_cfg_ver", -1)):
                    return False
                kk = KERNELS[self.cfg["kernel"]]
                kdir = kernel_dir_for(self.cfg["kernel"], self.cfg.get("kernel_dir") or "")
                exe = os.path.join(kdir, kk["exe"])
                if not os.path.isfile(exe + ".old") or not self._kill():
                    return False
                os.replace(exe + ".old", exe)
                self._kernel_swapped_at = 0
                self._fast_fails = 0
                log_write("新内核连续 3 次启动失败，已回滚到上一版（%s）" % exe)
                return True
        finally:
            self._maintenance_lock.release()

    def _prepare_run(self):
        """启动时的缺失内核下载也与手动更新互斥。"""
        with self._maintenance_lock:
            if self.stop_flag.is_set() or self._maintenance.is_set():
                return False
            try:
                self._build_command()
            except ValueError as e:
                if "未找到" not in str(e) and "请确认内核目录" not in str(e):
                    raise
                err, _kv = ensure_kernel(
                    self.cfg["kernel"], self.cfg["kernel_dir"], self.cfg.get("server"),
                    self.cfg.get("token"), emit=self.emit,
                    rig_name=self.cfg.get("rig_name") or "", cfg=self.cfg)
                if err:
                    raise ValueError("%s（%s）" % (e, err))
                self._build_command()  # 下载成功仍须验证入口，不能继续使用未赋值的命令
            return True

    def _run(self):
        try:
            if not self._prepare_run():
                return
        except Exception as e:  # noqa: BLE001
            self.state = "error"
            self.emit(event="error", msg=str(e))
            return
        self.state = "running"
        self.kernel_ver = kernel_local_version(self.cfg["kernel"],
                                              self.cfg.get("kernel_dir") or "")
        k = KERNELS[self.cfg["kernel"]]
        api_port, api_type = k["api_port"], k["api_type"]
        restarts = 0

        while not self.stop_flag.is_set():
            try:
                # ---- 游戏模式状态机（网吧式自动让卡：按游戏进程触发）
                if self.cfg.get("gamemode") and not self.remote_stop:
                    gp, glabel = find_game_process(self.cfg.get("games") or [])
                    if gp and not self.paused:
                        self.paused = True
                        self.game_proc = gp
                        self._kill()
                        self.emit(event="log", msg="🎮 游戏模式：检测到「%s」(%s)，暂停挖矿让出显卡" % (glabel, gp))
                    elif not gp and self.paused:
                        self.paused = False
                        self.game_proc = None
                        self.emit(event="log", msg="🎮 游戏模式：游戏进程已退出，恢复挖矿")
                elif self.paused and not self.remote_stop and not self.cfg.get("gamemode"):
                    # 游戏模式被关闭时解除暂停
                    self.paused = False
                    self.game_proc = None

                hold = self.paused or self.remote_stop or self._maintenance.is_set()
                with self._proc_lock:
                    proc = self.proc
                if hold and proc and proc.poll() is None:
                    self._kill()

                if (not hold) and (proc is None or proc.poll() is not None):
                    if proc is not None:
                        rc = proc.returncode
                        alive = time.time() - (getattr(self, "_proc_t0", 0) or time.time())
                        # 启动几十秒就退，算「起不来」；能跑满 1 分钟才算正常重启
                        fast_fails = (getattr(self, "_fast_fails", 0) + 1) if alive < 60 else 0
                        self._fast_fails = fast_fails
                        restarts += 1
                        log_write("矿工退出 rc=%s，存活 %.0f 秒（连续失败 %d 次）"
                                  % (rc, alive, fast_fails))
                        self.emit(event="log", msg="矿工进程退出(rc=%s)，%.0f 秒后自动拉起（第 %d 次）"
                                  % (rc, 10, restarts))
                        # ★ 新内核起不来 → 回滚到上一版，别让机器一直停摆
                        _swapped = getattr(self, "_kernel_swapped_at", 0) or 0
                        if fast_fails >= 3 and _swapped and time.time() - _swapped < 1800:
                            try:
                                if self._rollback_kernel(proc):
                                    self.emit(event="error", msg=(
                                        "新内核起不来（连续 3 次启动后立即退出），已自动回滚到上一版。\n"
                                        "请把这台机器的内核版本报给发布者——很可能是新内核与驱动/系统不兼容，"
                                        "或内核文件在该机器上没有正确落盘。"))
                                    continue
                            except Exception as e:  # noqa: BLE001
                                log_write("自动回滚失败: %s" % e)
                        self._kill()
                        if fast_fails >= 6:
                            self.state = "error"
                            self.emit(event="error", msg=(
                                "矿工内核连续 %d 次启动后立即退出（最近退出码 %s），已暂停自动重启。\n"
                                "常见原因：显卡驱动与内核版本不兼容、内核目录被安全软件拦截、"
                                "或内核缺少运行库。请检查后在左上角重新点「开始挖矿」。")
                                % (fast_fails, rc))
                            return
                        if self.stop_flag.wait(10):
                            break
                    launched_key = self._launch_miner()
                    if launched_key:
                        k = KERNELS[launched_key]
                        api_port, api_type = k["api_port"], k["api_type"]

                # 单内核独占巡检 + 其他挖矿程序 / 重复实例检测（每 30 秒一轮）
                self._tick = getattr(self, "_tick", 0) + 1
                if self._tick % 3 == 1:
                    try:
                        with self._proc_lock:
                            _own_live = [self.proc.pid] if (
                                self.proc and self.proc.poll() is None) else []
                            _cleared = kill_orphan_kernels(exclude_pids=_own_live, wait=False)
                        if _cleared:
                            self.emit(event="log",
                                      msg="⚠ 检测到多余挖矿内核并已清理（确保单内核运行）：%s"
                                      % ", ".join(_cleared))
                    except Exception as ex:  # noqa: BLE001
                        log_write("单内核巡检失败: %s" % ex)
                if self.cfg.get("check_other_miners", True) and self._tick % 3 == 1:
                    try:
                        own_pids = [self.proc.pid] if (
                            self.proc and self.proc.poll() is None) else []
                        found = detect_conflicts(own_pids,
                                                 [self.cfg.get("kernel_dir") or ""])
                        ign = set(x.lower() for x in (self.cfg.get("ignore_miners") or []))
                        found = [c for c in found if c["name"] not in ign]
                        if found != self.conflicts:
                            self.conflicts = found
                            self.emit(event="conflicts", items=found)
                            for c in found:
                                self.emit(event="log", msg="⚠ 检测到%s：%s（%s，PID %d）— 会抢占显卡，建议关闭"
                                          % ("本程序重复实例" if c["kind"] == "dup" else "其他挖矿程序",
                                             c["label"], c["name"], c["pid"]))
                    except Exception as ex:  # noqa: BLE001
                        log_write("冲突检测失败: %s" % ex)

                # 采集
                gpus = query_gpus()
                mi = poll_miner_api(api_type, api_port, len(gpus))
                map_gpu_rates(gpus, mi.get("gpu_rates") or [])
                model = (gpus[0].get("model") if gpus else "") or ""
                self.stats.update({
                    "ths": mi.get("ths") or 0.0,
                    "accepted": mi.get("accepted") or 0,
                    "rejected": mi.get("rejected") or 0,
                    "uptime": mi.get("uptime"),
                    "miner_alive": mi.get("alive", False),
                    "gpus": gpus, "model": model,
                    "income": estimate_income(model, mi.get("ths") or 0.0,
                                              self.cfg.get("server"), self.cfg.get("token"),
                                              self.cfg.get("rig_name") or ""),
                    "income_rate": _rate_cache.get("rate") or 0.0,
                    "income_cny": _rate_cache.get("cny") or 0.0,
                    "wallet": _rate_cache.get("wallet"),
                    "error": mi.get("error"),
                    "gamemode": bool(hold),
                    "game_proc": self.game_proc if self.paused else None,
                })
                self.emit(event="stats", **self.stats)

                # 群控上报（若仍停留在旧版 HTTP/8099，每 5 分钟尝试探测并平滑迁移至 HTTPS 443）
                if self.cfg.get("server") and self.cfg.get("token"):
                    if (str(self.cfg.get("server") or "").strip().rstrip("/").lower() in LEGACY_HTTP_SERVERS
                            and time.time() - getattr(self, "_https_mig_ts", 0.0) > 300):
                        self._https_mig_ts = time.time()
                        if migrate_server_to_https(self.cfg):
                            log_write("已自动将中控入口迁移至 HTTPS：%s" % self.cfg["server"])
                    try:
                        http_json(self.cfg["server"].rstrip("/") + "/api/report",
                                  timeout=12, method="POST", payload={
                                      "name": self.cfg.get("rig_name") or socket.gethostname().lower(),
                                      # display_name 是中控展示名（可改）；name 是机器身份（不可改）
                                      "display_name": self.cfg.get("display_name") or "",
                                      "token": self.cfg["token"],
                                      "client_version": CLIENT_VERSION,
                                      "hostname": socket.gethostname(),
                                      "ts": time.time(),
                                      "game_mode": bool(self.paused),
                                      "remote_stop": bool(self.remote_stop),
                                      "game_proc": self.game_proc if self.paused else None,
                                      "kernel": self.cfg.get("kernel"),
                                      "kernel_ver": self.kernel_ver or kernel_local_version(
                                          self.cfg.get("kernel"), self.cfg.get("kernel_dir") or ""),
                                      "pool_url": self.cfg.get("pool_url") or "",
                                      "conflicts": [c["label"] for c in self.conflicts],
                                      "wallet": self.cfg.get("wallet") or "",
                                      "gpus": gpus,
                                      "miners": [mi],
                                  })
                    except Exception as e:  # noqa: BLE001
                        msg = str(e)
                        if "401" in msg or "token mismatch" in msg:
                            self._heal_identity()
                            msg = ("接入码被中控拒绝（重装/更换目录/新旧版本并存导致）。"
                                   "客户端已自动换身份重试；若仍失败，可在中控该矿机卡片点"
                                   "『🔑 重置接入码』")
                            if not getattr(self, "_auth_warned", False):
                                self._auth_warned = True
                                self.emit(event="log", msg="⚠ " + msg)
                        log_write("中控上报失败: %s" % msg)

                # 内核日志已由 _start_log_reader 的泵线程转发，主循环不再阻塞读取
            except Exception as e:  # noqa: BLE001
                log_write("engine: %s" % e)
                self.emit(event="log", msg="引擎异常: %s" % e)
            self.stop_flag.wait(10)

        if self._kill():
            self.state = "stopped"
            self.emit(event="log", msg="已停止挖矿")
            self.emit(event="stopped")
        else:
            self.state = "error"
            self.emit(event="error", msg="矿工进程未能结束，请重试停止")


def set_autostart(enable, exe_path=None):
    """HKCU Run 键开机自启（GUI/注册表失败只返回错误信息，不抛异常）。"""
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run",
                             0, winreg.KEY_SET_VALUE)
        target = exe_path or (sys.executable if getattr(sys, "frozen", False)
                              else '"%s" "%s"' % (sys.executable, os.path.abspath(__file__)))
        if enable:
            winreg.SetValueEx(key, "BaPiMiner", 0, winreg.REG_SZ, target)
        else:
            try:
                winreg.DeleteValue(key, "BaPiMiner")
            except FileNotFoundError:
                pass
        winreg.CloseKey(key)
        return None
    except Exception as e:  # noqa: BLE001
        return str(e)


WATCHDOG_TASK = "BaPiMinerWatchdog"


def install_watchdog():
    """注册 Windows 计划任务：每 3 分钟检查客户端进程，意外退出就自动拉起。

    矿机场景里客户端一旦死亡就没人上报（内核是孤儿继续挖，中控失联，
    只能人工发现）。看门狗把「意外死亡」的最长失联时间压到 3 分钟。
    以当前用户注册（交互会话），失败只写日志不抛异常。
    任务本体跑 wscript 静默包装器：直接跑 bat 会每 3 分钟在桌面闪一次
    cmd 黑框（计划任务启动的是交互式 cmd.exe）。
    """
    if os.name != "nt" or not EXE_PATH:
        return
    try:
        bat = os.path.join(BASE, "_watchdog.bat")
        with open(bat, "w", encoding="ascii", newline="\r\n") as f:
            # 全量 tasklist 模糊匹配：升级窗口期进程名是 BaPiMiner.new.exe，
            # 精确匹配会把它当「死了」而误拉旧版，打断自替换。
            # 依次尝试：正式名 → .bak（升级改名成功但拉起失败）→ .new.exe（新包还在），
            # 三者都没有才放弃，避免升级失败后机器一直离线。
            f.write("\r\n".join([
                "@echo off",
                "tasklist /FO CSV 2>nul | find /I \"BaPiMiner\" >nul",
                "if not errorlevel 1 goto :eof",
                "if exist \"%s\" ( start \"\" \"%s\" & goto :eof )" % (EXE_PATH, EXE_PATH),
                "if exist \"%s.bak\" ( copy /y \"%s.bak\" \"%s\" >nul 2>nul & "
                "start \"\" \"%s\" & goto :eof )" % (EXE_PATH, EXE_PATH, EXE_PATH, EXE_PATH),
                "if exist \"%s.new.exe\" ( start \"\" \"%s.new.exe\" & goto :eof )" % (EXE_PATH, EXE_PATH),
            ]) + "\r\n")
        vbs = os.path.join(BASE, "_watchdog_run.vbs")
        with open(vbs, "w", encoding="ascii", newline="\r\n") as f:
            # Run(…, 0, False)：隐藏窗口运行 bat，桌面不再闪 cmd 黑框
            f.write('CreateObject("Wscript.Shell").Run """%s""", 0, False\r\n' % bat)
        subprocess.run(
            ["schtasks", "/Create", "/TN", WATCHDOG_TASK,
             "/TR", 'wscript.exe //B "%s"' % vbs, "/SC", "MINUTE", "/MO", "3", "/F"],
            capture_output=True, timeout=20,
            creationflags=CREATE_NO_WINDOW)
        log_write("看门狗计划任务已注册（每 3 分钟自检，静默运行）")
    except Exception as e:  # noqa: BLE001
        log_write("看门狗注册失败: %s" % e)


def remove_watchdog():
    """删除看门狗计划任务与脚本（两个自启开关都关掉时调用）。"""
    if os.name != "nt":
        return
    try:
        subprocess.run(["schtasks", "/Delete", "/TN", WATCHDOG_TASK, "/F"],
                       capture_output=True, timeout=20,
                       creationflags=CREATE_NO_WINDOW)
        log_write("看门狗计划任务已删除（不再自动拉起）")
    except Exception as e:  # noqa: BLE001
        log_write("看门狗删除失败: %s" % e)
    for p in (os.path.join(BASE, "_watchdog.bat"), os.path.join(BASE, "_watchdog_run.vbs")):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


def disable_watchdog():
    """停用但不删除：用户主动「退出」时调用，避免 3 分钟后被拉回来。"""
    if os.name != "nt":
        return
    try:
        subprocess.run(["schtasks", "/Change", "/TN", WATCHDOG_TASK, "/DISABLE"],
                       capture_output=True, timeout=20,
                       creationflags=CREATE_NO_WINDOW)
        log_write("看门狗已停用（下次手动启动程序会自动恢复）")
    except Exception as e:  # noqa: BLE001
        log_write("看门狗停用失败: %s" % e)


# ---------------------------------------------------------------- 系统托盘

def res_path(name):
    """资源文件路径：打包后取 _MEIPASS，源码运行取脚本目录。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


def brand_logo(size=64):
    """品牌徽章 PNG（打包内置），缺文件返回 None。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return None
    p = res_path("bapiminer-%d.png" % size)
    if not os.path.isfile(p):
        return None
    try:
        return Image.open(p).convert("RGBA")
    except Exception:  # noqa: BLE001
        return None


def make_tray_image(size=64):
    """托盘图标：优先用品牌徽章，缺资源时退回程序化绘制的绿色矿镐。"""
    img = brand_logo(size)
    if img is not None:
        return img
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001
        return None
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([1, 1, size - 2, size - 2], radius=size // 4,
                        fill=(32, 197, 100, 255))
    w = max(3, size // 9)
    top, bot = int(size * 0.30), int(size * 0.72)
    lx, rx, mx = int(size * 0.26), int(size * 0.74), size // 2
    for a, b in (((lx, bot), (lx, top)), ((lx, top), (mx, int(size * 0.56))),
                 ((mx, int(size * 0.56)), (rx, top)), ((rx, top), (rx, bot))):
        d.line([a, b], fill=(255, 255, 255, 255), width=w)
    return img


class TrayIcon:
    """Windows 通知区图标。点关闭只收进托盘，右键菜单「退出」才是真退出。"""

    def __init__(self, root, engine, ui_queue):
        self.root = root
        self.engine = engine
        self.q = ui_queue
        self.icon = None

    def _post(self, kind):
        # 托盘线程不能直接碰 tkinter，统一丢回 UI 队列由主线程处理
        try:
            self.q.put({"event": kind})
        except Exception:  # noqa: BLE001
            pass

    def start(self):
        try:
            import pystray
        except Exception as e:  # noqa: BLE001
            log_write("托盘不可用（pystray 缺失）: %s" % e)
            return False
        img = make_tray_image()
        if img is None:
            log_write("托盘不可用（Pillow 缺失）")
            return False
        try:
            menu = pystray.Menu(
                pystray.MenuItem("打开主界面", lambda *_: self._post("tray_show"), default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("▶ 开始挖矿", lambda *_: self._post("tray_start")),
                pystray.MenuItem("■ 停止挖矿", lambda *_: self._post("tray_stop")),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出（并关闭挖矿内核）", lambda *_: self._post("tray_quit")),
            )
            self.icon = pystray.Icon("BaPiMiner", img, "扒皮矿工·矿机端 · 后台运行中", menu)
            threading.Thread(target=self._run, daemon=True).start()
            return True
        except Exception as e:  # noqa: BLE001
            log_write("托盘启动失败: %s" % e)
            return False

    def _run(self):
        try:
            self.icon.run()
        except Exception as e:  # noqa: BLE001
            log_write("托盘运行异常: %s" % e)

    def set_tip(self, text):
        try:
            if self.icon and text:
                self.icon.title = text
                self.icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    def notify(self, msg, title="扒皮矿工·矿机端"):
        try:
            if self.icon:
                self.icon.notify(msg, title)
        except Exception:  # noqa: BLE001
            pass

    def stop(self):
        """停止托盘图标，并确保通知区里的图标被真正注销。

        pystray 的 Icon.stop() 只 join setup 线程，主循环线程里的
        NIM_DELETE（_hide）是异步的——如果进程紧接着 os._exit(0)，
        图标就会以「幽灵」形式残留在通知区（鼠标移上去还在、点了没反应）。
        这里额外等一小段时间，让 NIM_DELETE 有机会跑完。
        """
        ic = self.icon
        self.icon = None
        if not ic:
            return
        try:
            ic.stop()
        except Exception:  # noqa: BLE001
            pass
        # pystray 的 _hide() 在主循环 finally 里执行，等它自然结束
        try:
            th = getattr(ic, "_thread", None)
            if th is not None and th.is_alive():
                th.join(timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)


# ---------------------------------------------------------------- GUI

def run_gui():
    """Web 壳：引擎/看门狗/自更新/矿池规则全部保留，UI 由本地 HTTP + Edge app 窗口承载。

    传输设计（pywebview 的 pythonnet 编组在本机实测不可靠，弃用其 js_api）：
      Python → JS：出站队列，JS 每 400ms fetch /<token>/api/poll?since=N 增量拉取
      JS → Python：POST /<token>/api/action {op, args}
    窗口：msedge --app=（Win11 自带 Chromium 壳）。关窗 ≠ 退出：挖矿继续，托盘可重开。
    """
    from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

    # -- 单实例（重复实例会各拉一个矿工抢同一张卡，算力不升反降）
    if not acquire_single_instance():
        log_write("启动被拦：已有一个实例在运行（单实例互斥锁被占）")
        # 把已有实例的窗口调到前台，而不是弹「已在运行」错误框——
        # 用户双击多次的预期就是「调出界面」，不是报错
        # 注意：_find_app_window 已在托盘幂等改造中改名为 _find_app_windows（复数），
        # 这里必须用复数版，否则 NameError → 整个单实例分支炸掉。
        _wins = _find_app_windows()
        hwnd = _wins[-1] if _wins else 0
        if hwnd:
            try:
                u32 = ctypes.windll.user32
                u32.ShowWindow(hwnd, 9)          # SW_RESTORE
                u32.SetForegroundWindow(hwnd)
                return 1
            except Exception:  # noqa: BLE001
                pass
        # 注意：这里不要写 "import ctypes"。
        # 本函数（run_gui）里如果出现 "import ctypes"，Python 会把 ctypes
        # 判定为 run_gui 的局部变量，于是 run_gui 内所有嵌套函数
        # （open_window 等）引用 ctypes.xxx 时都会抛
        # NameError: cannot access free variable 'ctypes' ...
        # 那会让「复用已有窗口」分支静默失败，退化成每次点托盘都新开窗口
        # —— 正是用户反馈的「点几次就出来几个界面」。
        # 文件顶部已有模块级 import ctypes，直接用即可。
        # 没有窗口（用户点 X 关掉了）→ 通知正在运行的实例开一个，然后静默退出。
        # 不再弹「已在运行」的模态框：那只会让人以为程序坏了，而且模态框会一直卡着。
        try:
            with open(SHOW_SIGNAL, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except OSError:
            pass
        for _ in range(25):                 # 最多等 5 秒，看窗口有没有被拉起来
            if _find_app_windows():
                log_write("启动被拦：已通知运行中的实例打开界面")
                return 1
            time.sleep(0.2)
        # 兜底：运行中的实例没响应（卡死/无 UI），才提示用户
        ctypes.windll.user32.MessageBoxW(
            0, "本机已经有一个 扒皮矿工·矿机端在运行，但它没能打开界面。\n\n"
               "请到任务栏右下角的「隐藏的图标」里找它，或右键托盘图标选「打开主界面」。\n"
               "如果实在找不到，可在任务管理器结束 BaPiMiner.exe 后重新启动本程序。",
            "扒皮矿工已在运行", 0x00000030)
        return 1

    # 内核目录改结构为「每内核一个子目录」：
    # 旧布局把不同内核的文件平铺到同一目录，
    # WildRig 带加壳自校验，同目录混入别的内核文件会被判定为篡改。
    try:
        _migrate_kernel_layout()
    except Exception as e:  # noqa: BLE001
        log_write("内核目录整理异常: %r" % e)

    cfg = {}
    _fresh_install = not os.path.isfile(CONFIG_FILE)
    if not _fresh_install:
        try:
            cfg = json.load(open(CONFIG_FILE, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cfg = {}
    for k, v in DEFAULT_CFG.items():
        cfg.setdefault(k, v)
    if _fresh_install:
        # 全新安装：探一下新域名，没生效就用老域名，避免装完连不上中控
        cfg["server"] = pick_default_server()
        log_write("首次启动，选择中控入口：%s" % cfg["server"])
    if not cfg.get("server"):
        cfg["server"] = DEFAULT_CFG["server"]
    elif not _fresh_install and migrate_server_to_https(cfg):
        log_write("已自动将中控入口迁移至 HTTPS：%s" % cfg["server"])
    # 内核目录检测一径条件：
    # 检测应当在“内核子目录”下，
    # 老布局是平铺在根目录，新布局已分目录。
    if cfg.get("kernel_dir") and not any(
            os.path.isfile(os.path.join(kernel_dir_for(k, cfg["kernel_dir"]), v["exe"]))
            for k, v in KERNELS.items()):
        cfg["kernel_dir"] = DEFAULT_CFG["kernel_dir"]
    identity_reset = ensure_machine_identity(cfg)
    if identity_reset:
        log_write("检测到配置来自另一台机器（复制安装），已切换为本机身份重新注册")
    if not cfg.get("token"):
        cfg["token"] = "rig-" + os.urandom(8).hex()
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
    # display_name 初始取 rig_name（机器身份不可改，显示名可改）
    if not cfg.get("display_name"):
        cfg["display_name"] = cfg.get("rig_name") or socket.gethostname().lower()

    q = queue.Queue()
    engine = MiningEngine(cfg, q)

    # ================================================================
    # 状态仓：原 Tk 变量 → 纯 Python 状态 + 出站队列
    # ================================================================
    S = {
        "kernel": cfg["kernel"],
        "brand": None,               # 当前矿池品牌 id
        "nodes": [], "shown": [],    # 品牌下的候选节点与展示文本
        "fields": {                  # 输入框实时回传（等价原 tk.StringVar）
            "wallet": cfg["wallet"], "games": ", ".join(cfg.get("games") or []),
            "server": cfg["server"], "token": cfg["token"],
            "rig_name": cfg["rig_name"], "worker": cfg["worker"],
            "kernel_dir": cfg["kernel_dir"], "pool_url": cfg["pool_url"],
            "display_name": cfg.get("display_name") or cfg["rig_name"],
        },
        "toggles": {
            "autostart": bool(cfg.get("autostart")),
            "autostart_mining": bool(cfg.get("autostart_mining")),
            "gamemode": bool(cfg.get("gamemode")),
            "autorestart": bool(cfg.get("autorestart")),
            "check_other_miners": bool(cfg.get("check_other_miners", True)),
            "auto_update": bool(cfg.get("auto_update", True)),
        },
        # 首次登录待改密：{"username":..., "password":...}，非空时界面渲染改密表单
        "acct_pwd_pending": {},
    }
    latest_meta = {}            # kernel_key -> 中控版本条目
    conflict_items = []
    log_buf = []                # 最近日志（页面重开时回放）
    quitting = [False]
    close_hits = [0.0]
    # ---- 出站队列（Python → JS 轮询）----
    _ob_lock = threading.Lock()
    _outbox = []
    _ob_ver = [0]
    _ui_token = os.urandom(12).hex()

    def push(obj):
        with _ob_lock:
            _outbox.append(obj)
            _ob_ver[0] += 1
            if len(_outbox) > 600:          # 客户端掉线太久就截断，前端会自愈重拉
                del _outbox[:len(_outbox) - 600]

    def poll_outbox(since):
        with _ob_lock:
            ver = _ob_ver[0]
            n = len(_outbox)
            # since 是与 _ob_ver 同语义的累计游标。cap 截断后 len(_outbox) < ver，
            # 必须换算成列表尾部偏移；曾用 _outbox[since:] 直接当索引用——
            # ver 超过 cap 后切片越界返回空列表，UI 永远收不到新推送（数据全 0）。
            if since < 0 or since > ver or ver - since > n:
                return {"ver": ver, "reset": True,
                        "items": list(_outbox[-300:])}
            return {"ver": ver, "reset": False,
                    "items": _outbox[n - (ver - since):]}

    # ---------------- 日志 ----------------
    def tag_of(msg):
        if msg.startswith(("✓", "已恢复", "游戏模式已开启")):
            return "ok"
        if msg.startswith(("错误", "失败", "✕")) or "失败:" in msg or "失败: " in msg:
            return "err"
        if msg.startswith(("🎮",)):
            return "gm"
        if msg.startswith(("⬇", "提示", "首次", "⟳")):
            return "warn"
        return "dim"

    def append_log(msg):
        entry = {"t": "log", "ts": time.strftime("%H:%M:%S"),
                 "msg": msg, "tag": tag_of(msg)}
        log_buf.append(entry)
        if len(log_buf) > 400:
            del log_buf[:len(log_buf) - 400]
        push(entry)

    if identity_reset:
        append_log("⚠ 这份配置是从别的矿机复制过来的，已自动切换成本机身份"
                   "（新机器名与新接入码），中控上原来的那台机器不受影响")

    def clear_log():
        del log_buf[:]
        push({"t": "log_clear"})

    # ---------------- 通用 ----------------
    def is_mining():
        return bool(engine.proc and engine.proc.poll() is None)

    def persist_cfg():
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError as e:
            append_log("配置保存失败: %s" % e)

    def persist_engine_cfg():
        # GUI 可能已更新账号/开关等字段，不能用引擎启动时的整份配置覆盖它们。
        snapshot = dict(cfg)
        snapshot.update({key: engine.cfg[key] for key in
                         ("kernel", "kernel_dir", "pool_url", "display_name")
                         if key in engine.cfg})
        if not save_config(snapshot):
            q.put({"event": "log", "msg": "配置保存失败，请检查目录是否可写"})

    engine.persist = persist_engine_cfg

    def sync_identity(name, token):
        """引擎 401 自愈后把新身份同步到状态仓并落盘（否则下次启动又用回旧令牌）。"""
        cfg["rig_name"] = name
        cfg["token"] = token
        if not cfg.get("display_name"):
            cfg["display_name"] = name
        try:
            S["fields"]["token"] = token
        except Exception:  # noqa: BLE001
            pass
        persist_cfg()
        append_log("本机已用新身份「%s」重新接入中控" % name)

    engine.on_identity = sync_identity

    def sync_server(url):
        """中控下发 set_server 后：更新状态仓 + 落盘（下次启动也走新地址）。"""
        cfg["server"] = url
        try:
            S["fields"]["server"] = url
        except Exception:  # noqa: BLE001
            pass
        persist_cfg()
        append_log("中控地址已切换为 %s（中控下发，已保存）" % url)

    engine.on_server = sync_server

    def parse_games(txt):
        return [x.strip().lower() for x in re.split(r"[,，;；\s]+", txt or "") if x.strip()]

    def set_running(on):
        push({"t": "runbtn", "on": on})
        push({"t": "pill",
              "text": "运行中" if on else "已停止",
              "kind": "run" if on else "stop"})

    # ---------------- 挖矿配置卡（内核 chips） ----------------
    def kchips_payload():
        k = KERNELS.get(S["kernel"]) or {}
        ok, ver, _exe = kernel_installed(S["kernel"], S["fields"]["kernel_dir"])
        return {"t": "kchips",
                "items": {key: {"label": kk["label"]} for key, kk in KERNELS.items()},
                "active": S["kernel"],
                "hint": "%s · 开发者费 %s · %s" % (
                    k.get("label") or S["kernel"], k.get("dev_fee") or "—",
                    ("已装 v%s" % ver) if ok else "未安装，挖矿前会自动下载"),
                "hint_kind": "" if ok else "amb"}

    def refresh_kchips():
        push(kchips_payload())

    def pick_kernel(key):
        if key not in KERNELS or S["kernel"] == key:
            return
        S["kernel"] = key
        cfg["kernel"] = key
        persist_cfg()
        refresh_kchips()
        refresh_kernels()
        append_log("内核已切换为 %s%s" % (
            KERNELS[key]["label"],
            "，停止再开始挖矿后生效" if is_mining() else ""))

    # ---------------- 矿池品牌 / 节点（中国直连优先，已关闭自定义矿池） ----------------
    brand_choices = [("%s  %s" % (b["name"], b["fee"]), b["id"]) for b in POOL_BRANDS]

    def brand_id_of_url(url):
        b, _n = brand_of_url(url)
        return b["id"] if b else POOL_BRANDS[0]["id"]

    def shown_text(n):
        u = node_url(n)
        return node_display(n, _NODE_MS[u] if u in _NODE_MS else None)

    def pool_payload(hint=None, hint_kind="mut", speed_disabled=False, speed_label="测速"):
        bid = S["brand"]
        return {"t": "pool",
                "brands": [{"id": b_, "name": lbl} for lbl, b_ in brand_choices],
                "brand": bid,
                "nodes": [{"url": node_url(n), "label": shown_text(n)} for n in S["nodes"]],
                "node": S["fields"]["pool_url"],
                "custom_visible": False,
                "custom_value": "",
                "hint": hint or "", "hint_kind": hint_kind,
                "speed_disabled": speed_disabled or (not S["nodes"]),
                "speed_label": speed_label}

    def refresh_node_list(keep_url=None):
        bid = S["brand"]
        if not any(b["id"] == bid for b in POOL_BRANDS):
            bid = POOL_BRANDS[0]["id"]
            S["brand"] = bid
        nodes, tier = pool_candidates(bid)
        S["nodes"] = nodes
        S["shown"] = [shown_text(n) for n in nodes]
        target = keep_url if any(node_url(n) == keep_url for n in nodes) else \
            (node_url(nodes[0]) if nodes else "")
        if target:
            S["fields"]["pool_url"] = target
        b = pool_brand(bid)
        hidden = len(b["nodes"]) - len(nodes) if b else 0
        hint = TIER_HINT[tier] + ("；已隐藏 %d 个海外节点" % hidden if hidden else "") + " · 已关闭自定义矿池"
        push(pool_payload(hint=hint,
                          hint_kind="grn" if tier in (REGION_CN, REGION_HMT) else "amb"))

    def api_set_brand(bid):
        if bid not in [c[1] for c in brand_choices]:
            return
        S["brand"] = bid
        refresh_node_list()
        if S["nodes"]:
            append_log("矿池切换为 %s，节点 %s（保存后重新开始挖矿生效）" % (
                [lbl for lbl, b in brand_choices if b == bid][0],
                shown_text(S["nodes"][0])))

    def api_pick_node(url):
        for n in S["nodes"]:
            if node_url(n) == url:
                S["fields"]["pool_url"] = url
                push(pool_payload())
                return

    def do_speedtest():
        nodes = list(S["nodes"])
        if not nodes:
            return
        push(pool_payload(speed_disabled=True, speed_label="测速中…"))

        def work():
            res = {node_url(n): probe_node(n["host"], n["port"]) for n in nodes}
            _NODE_MS.update(res)
            q.put({"event": "_speedtest_apply"})
        threading.Thread(target=work, daemon=True).start()

    def speedtest_apply():
        refresh_node_list(S["fields"]["pool_url"])
        ok = sum(1 for n in S["nodes"] if _NODE_MS.get(node_url(n)))
        append_log("节点测速完成：%d/%d 可达" % (ok, len(S["nodes"])))

    # ---------------- 收益 ----------------
    def income_payload(rate=None, cny=None, wallet=None):
        wl = wallet if wallet is not None else _rate_cache.get("wallet")
        meta = "等待中控同步收益率…"
        if rate and cny:
            meta = "总算力 × 全网均价 %.4f USDT/TH/s/天 × 汇率 %.2f（vminers PRL 实测榜）" % (
                rate, cny)
        disp, disp2, bar, note = "—", "—", 0, "绑定钱包后自动同步矿池余额"
        if wl:
            coin = (wl.get("coin") or "prl").upper()
            disp2 = "%s %s" % (
                ("%.4f" % wl["total"]) if wl.get("total") is not None else "—", coin)
            bar = wl.get("pct") or 0
            note = "已到起付线 %.2f %s 的 %.0f%%%s" % (
                wl.get("threshold") or 0, coin, bar,
                "，达到后矿池自动打款" if bar < 100 else "，已可打款")
        return {"t": "income", "disp": disp, "meta": meta,
                "disp2": disp2, "bar": bar, "note": note}

    def update_income_ui(rate=None, cny=None, wallet=None):
        push(income_payload(rate, cny, wallet))

    def refresh_income_async():
        if quitting[0]:
            return
        sv, tv, rv = (S["fields"]["server"].strip(), S["fields"]["token"].strip(),
                      S["fields"]["rig_name"].strip())
        if sv and tv:
            def work():
                refresh_rates(sv, tv, rv)
                q.put({"event": "income_meta"})
            threading.Thread(target=work, daemon=True).start()
        t = threading.Timer(300, refresh_income_async)
        t.daemon = True
        t.start()

    # ---------------- 系统设置：内核管理 ----------------
    def kernel_rows_payload():
        rows = []
        for key, k in KERNELS.items():
            ok, ver, _exe = kernel_installed(key, S["fields"]["kernel_dir"])
            meta = latest_meta.get(key) or {}
            lv = str(meta.get("version") or "")
            if ok:
                st, dot_ok = "已安装 v%s" % (ver or "未知"), True
            else:
                st, dot_ok = "未安装", False
            bits = []
            if lv:
                bits.append("中控最新 v%s" % lv)
                if meta.get("size"):
                    bits.append("%.1f MB" % (meta["size"] / 1048576.0))
                if not ok:
                    bits.append("可安装")
                elif ver and ver != lv:
                    bits.append("有新版本，可更新")
                else:
                    bits.append("已是最新")
            else:
                bits.append("点「检测最新版」查看可用版本")
            if not ok:
                btn_text, btn_kind = "安装", "soft"
            elif lv and ver and ver != lv:
                btn_text, btn_kind = "更新到 v%s" % lv, "soft"
            else:
                btn_text, btn_kind = "重装", "ghost"
            rows.append({"key": key, "label": k["label"], "note": k.get("note") or "",
                         "ok": dot_ok, "st": st,
                         "info": "  ·  ".join(bits), "btn_text": btn_text,
                         "btn_kind": btn_kind, "sel": S["kernel"] == key})
        return rows

    def refresh_kernels():
        push({"t": "kernel_rows", "rows": kernel_rows_payload()})

    def select_kernel(key):
        if key not in KERNELS:
            return
        S["kernel"] = key
        cfg["kernel"] = key
        refresh_kchips()
        refresh_kernels()

    def do_kernel_action(key, force=False):
        if key not in KERNELS:
            return
        k = KERNELS[key]
        ok, ver, _exe = kernel_installed(key, S["fields"]["kernel_dir"])
        target = str((latest_meta.get(key) or {}).get("version") or "")
        if ok and ver and target and ver == target and not force:
            push({"t": "confirm",
                  "msg": "%s 已是中控最新版 v%s。\n\n仍要重新下载覆盖吗？" % (k["label"], ver),
                  "action": "kernel_action", "arg": key})
            return
        append_log("⬇ 正在从中控获取 %s ..." % k["label"])
        settings = current_cfg()

        def work():
            ok, note = engine.install_kernel(key, force=True, settings=settings)
            q.put({"event": "log", "msg": ("✓ " if ok else "✕ ") + note})
            q.put({"event": "refresh_kernels"})
        threading.Thread(target=work, daemon=True).start()

    def refresh_latest():
        sv, tv = S["fields"]["server"].strip(), S["fields"]["token"].strip()

        def work():
            q.put({"event": "log", "msg": "⟳ 正在向中控查询最新内核版本..."})
            cat = fetch_kernel_catalog(sv, tv)
            if not cat:
                q.put({"event": "log",
                       "msg": "✕ 未取到版本信息（中控离线，或中控还没检查过内核）"})
                return
            q.put({"event": "latest_kernels", "catalog": cat})
        threading.Thread(target=work, daemon=True).start()

    # ---------------- 冲突提示条 ----------------
    def on_kill_conflicts():
        items = list(conflict_items)
        if not items:
            return
        res = kill_pids([c["pid"] for c in items])
        okn = sum(1 for v in res.values() if v)
        append_log("✓ 已关闭 %d 个冲突进程（共 %d 个）" % (okn, len(items)))
        conflict_items.clear()
        push({"t": "conflict", "on": False, "text": ""})

    def on_ignore_conflicts():
        names = [c["name"] for c in conflict_items]
        ig = list(cfg.get("ignore_miners") or [])
        for n in names:
            if n not in ig:
                ig.append(n)
        cfg["ignore_miners"] = ig
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
        conflict_items.clear()
        push({"t": "conflict", "on": False, "text": ""})
        append_log("已忽略冲突提醒：%s" % "、".join(names))

    # ---------------- 配置读写 ----------------
    def current_cfg():
        c = dict(cfg)
        f, t = S["fields"], S["toggles"]
        c.update({
            "kernel": S["kernel"], "kernel_dir": f["kernel_dir"].strip(),
            "algo": "PRL (Pearl)",
            "pool_url": f["pool_url"].strip(),
            "wallet": f["wallet"].strip(), "worker": f["worker"].strip() or "rig",
            "autostart": t["autostart"], "autostart_mining": t["autostart_mining"],
            "autorestart": t["autorestart"], "gamemode": t["gamemode"],
            "check_other_miners": t["check_other_miners"], "auto_update": t["auto_update"],
            "games": parse_games(f["games"]),
            "server": f["server"].strip(), "token": f["token"].strip(),
            "rig_name": f["rig_name"].strip() or socket.gethostname().lower(),
            "display_name": f.get("display_name", "").strip() or c.get("display_name") or "",
        })
        return c

    def save_cfg(quiet=False):
        new_cfg = current_cfg()
        if not is_official_pool_url(new_cfg["pool_url"]):
            new_cfg["pool_url"] = _default_pool_url()
            S["fields"]["pool_url"] = new_cfg["pool_url"]
            append_log("⚠ 已关闭自定义矿池，已自动切回官方默认节点：%s" % pool_display(new_cfg["pool_url"]))
        if new_cfg["autostart"] != cfg.get("autostart"):
            err = set_autostart(new_cfg["autostart"])
            if err:
                append_log("开机自启设置失败: %s" % err)
        cfg.clear(); cfg.update(new_cfg)
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError as e:
            append_log("配置保存失败: %s" % e)
        push({"t": "rig", "wallet": short_addr(cfg["wallet"]) or "未设置"})
        if not quiet:
            append_log("✓ 设置已保存")
            push({"t": "toast", "kind": "",
                  "msg": "设置已保存。修改矿池/钱包后请重新开始挖矿生效。"})

    # ---------------- 启停 ----------------
    def on_start():
        try:
            save_cfg(quiet=True)
            build_cmd(cfg["kernel"], cfg["kernel_dir"], cfg["algo"],
                      cfg["pool_url"], cfg["wallet"], cfg["worker"])  # 预检
        except ValueError as e:
            push({"t": "toast", "kind": "warn", "msg": "还差一步：%s" % e})
            return
        if not engine.start(cfg):
            append_log("暂未启动：引擎已运行、正在维护或旧进程尚未退出，请查看运行状态")
            return
        set_running(True)

    def on_stop():
        engine.stop()
        set_running(False)

    def on_pill():
        live = engine.supervisor_alive() and not engine.stop_flag.is_set()
        on_stop() if live else on_start()

    # ---------------- 开关 / 输入（JS → Python） ----------------
    def set_toggle(key, val):
        if key not in S["toggles"]:
            return
        S["toggles"][key] = bool(val)
        if key == "gamemode":
            engine.cfg["gamemode"] = bool(val)
            append_log("🎮 游戏模式已%s" % (
                "开启：检测到游戏进程时自动停挖让卡" if val else "关闭：始终挖矿"))
        elif key == "check_other_miners":
            engine.cfg["check_other_miners"] = bool(val)
        elif key == "auto_update":
            engine.cfg["auto_update"] = bool(val)
        elif key in ("autostart", "autostart_mining"):
            # 这两个必须立刻生效 + 立刻落盘：
            #   只改内存的话，用户取消勾选后直接关窗口，下次启动仍按旧配置自启/自挖。
            if key == "autostart":
                err = set_autostart(bool(val))
                if err:
                    append_log("开机自启设置失败: %s" % err)
            else:
                engine.cfg["autostart_mining"] = bool(val)
            save_cfg(quiet=True)
            if S["toggles"].get("autostart") or S["toggles"].get("autostart_mining"):
                install_watchdog()
            else:
                remove_watchdog()
            append_log("✓ %s已%s（已保存）" % (
                "开机启动" if key == "autostart" else "启动后自动挖矿",
                "开启" if val else "关闭"))

    # D7：这些字段在客户端**只读**，任何写入请求一律丢弃。
    #   server / token —— 决定矿机连到哪台中控、以什么身份上报。
    #                    可改 = 可被指向假中控，或冒充他人矿机抢槽位。
    #   rig_name —— 机器身份。改了服务端 WHERE name=? 匹配不上 → 矿机看似掉线。
    READONLY_FIELDS = ("server", "token", "rig_name")

    def set_field(key, val):
        if key not in S["fields"]:
            return
        if key in READONLY_FIELDS:
            append_log("⚠ 「%s」不可修改（中控地址 / 接入码 / 机器标识由中控统一管理）"
                       % {"server": "中控地址", "token": "接入口令",
                          "rig_name": "机器标识"}[key])
            # 把界面值回滚成当前真实值
            push({"t": "field_reset", key: key, val: S["fields"].get(key, "")})
            return
        if key == "pool_url":
            if not is_official_pool_url(val):
                append_log("⚠ 已关闭自定义矿池，仅允许选择内置官方矿池节点")
                return
            S["fields"]["pool_url"] = str(val).strip().lower()
            return
        S["fields"][key] = str(val)
        if key == "games":
            engine.cfg["games"] = parse_games(val)
        elif key == "kernel_dir":
            refresh_kernels()
            refresh_kchips()
        elif key == "display_name":
            # 显示名可改：立即落盘并随下次 report 同步到中控
            cfg["display_name"] = str(val).strip()
            persist_cfg()

    # ---------------- 中控账号（多用户） ----------------
    def acct_payload():
        """当前中控账号态，供 UI 渲染。"""
        pend = S.get("acct_pwd_pending") or {}
        return {"logged": bool(cfg.get("user_token")),
                "username": cfg.get("username") or "",
                "user_id": int(cfg.get("user_id") or 0),
                "is_admin": bool(cfg.get("is_admin")),
                # 归属状态：登录成功后由服务端告知（bound=True 表示本次登录
                # 把无主矿机绑定到了本账号）；解绑后置 False。
                "bound": bool(cfg.get("rig_bound")),
                # 待改密状态：首次登录被要求改密时非空，界面据此渲染改密表单
                "pwd_required": ({"username": pend.get("username") or ""}
                                 if pend else None)}

    def push_acct():
        push({"t": "acct", "acct": acct_payload()})

    def _server_api(path, payload=None, method="POST", timeout=15):
        """调用中控 HTTP 接口（带机器接入码）。返回 dict 或 None。"""
        base = (cfg.get("server") or "").rstrip("/")
        if not base:
            return {"ok": False, "error": "未配置中控地址"}
        try:
            return http_json(base + path, timeout=timeout, method=method,
                             headers={"X-Rig-Token": cfg.get("token") or ""},
                             payload=payload)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def do_user_login(username, password):
        """矿机端登录 → 中控校验机器身份 + 账号密码 → 首次登录自动绑定本机。"""
        username = (username or "").strip()
        if not username or not password:
            push({"t": "toast", "kind": "warn", "msg": "请填写用户名和密码"})
            return
        push({"t": "toast", "kind": "", "msg": "正在登录中控…"})
        r = _server_api("/api/rig_login",
                        {"rig": cfg.get("rig_name") or socket.gethostname().lower(),
                         "username": username, "password": password})
        if not r or not r.get("ok"):
            msg = (r or {}).get("error") or "登录失败"
            push({"t": "toast", "kind": "err", "msg": "登录失败：" + msg})
            append_log("✕ 中控登录失败：%s" % msg)
            return
        # ★ 部署预置账号：首次登录必须先改密（服务端不放行 token）
        if r.get("need_password_change"):
            S["acct_pwd_pending"] = {"username": username, "password": password}
            push({"t": "acct_pwd_required", "username": username})
            push({"t": "toast", "kind": "warn",
                  "msg": "首次登录：请先设置新密码"})
            append_log("首次登录要求修改初始密码")
            return
        u = r.get("user") or {}
        cfg["user_token"] = r.get("token") or ""
        cfg["username"] = u.get("username") or username
        cfg["user_id"] = int(u.get("id") or 0)
        cfg["is_admin"] = bool(u.get("is_admin"))
        # 服务端会回传 bound 标志：本机此前是无主矿机（首次绑定）还是已属该账号
        bound = bool(r.get("bound"))
        cfg["rig_bound"] = True
        persist_cfg()
        push_acct()
        if bound:
            push({"t": "toast", "kind": "",
                  "msg": "✓ 已登录 %s，本机已绑定到该账号" % cfg["username"]})
            append_log("✓ 已登录中控账号 %s，本机绑定到该账号名下" % cfg["username"])
        else:
            push({"t": "toast", "kind": "",
                  "msg": "✓ 已登录 %s（本机此前已属该账号）" % cfg["username"]})
            append_log("✓ 已登录中控账号 %s" % cfg["username"])

    def do_user_register(username, password):
        """矿机端注册 → 拿到账号后自动登录完成挂载。"""
        username = (username or "").strip()
        if not username or not password:
            push({"t": "toast", "kind": "warn", "msg": "请填写用户名和密码"})
            return
        push({"t": "toast", "kind": "", "msg": "正在注册…"})
        base = (cfg.get("server") or "").rstrip("/")
        try:
            r = http_json(base + "/api/auth/register", timeout=15, method="POST",
                          payload={"username": username, "password": password})
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "error": str(e)}
        if not r or not r.get("ok"):
            msg = (r or {}).get("error") or "注册失败"
            push({"t": "toast", "kind": "err", "msg": "注册失败：" + msg})
            append_log("✕ 中控注册失败：%s" % msg)
            return
        append_log("✓ 中控账号 %s 注册成功，正在登录…" % username)
        do_user_login(username, password)

    def do_user_logout():
        """退出登录：只清本地登录态，本机仍归原账号（解绑是另一个动作）。"""
        tok = cfg.get("user_token") or ""
        if tok:
            try:
                http_json((cfg.get("server") or "").rstrip("/") + "/api/auth/logout",
                          timeout=8, method="POST",
                          headers={"X-User-Token": tok}, payload={})
            except Exception:  # noqa: BLE001
                pass
        cfg["user_token"] = ""
        cfg["username"] = ""
        cfg["user_id"] = 0
        cfg["is_admin"] = False
        persist_cfg()
        push_acct()
        push({"t": "toast", "kind": "", "msg": "已退出中控账号"})
        append_log("已退出中控账号登录")

    def do_user_unbind():
        """解绑本机：解除本机与当前账号的归属关系。"""
        tok = cfg.get("user_token") or ""
        if not tok:
            push({"t": "toast", "kind": "warn", "msg": "当前未登录，无法解绑"})
            return
        base = (cfg.get("server") or "").rstrip("/")
        try:
            r = http_json(base + "/api/rig_unbind", timeout=15, method="POST",
                          headers={"X-User-Token": tok},
                          payload={"rig": cfg.get("rig_name") or socket.gethostname().lower()})
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "error": str(e)}
        if not r or not r.get("ok"):
            msg = (r or {}).get("error") or "解绑失败"
            push({"t": "toast", "kind": "err", "msg": "解绑失败：" + msg})
            return
        do_user_logout()
        cfg["rig_bound"] = False
        persist_cfg()
        push_acct()
        push({"t": "toast", "kind": "",
              "msg": "已解绑本机（变回未绑定，可用其他账号登录绑定）"})
        append_log("已解绑本机与账号的归属关系，本机回到未绑定状态")

    def do_user_change_password(old_pwd, new_pwd):
        """修改中控账号密码（首次登录强制改密 / 自助改密）。"""
        old_pwd = str(old_pwd or "")
        new_pwd = str(new_pwd or "")
        if not old_pwd or not new_pwd:
            push({"t": "toast", "kind": "warn", "msg": "请填写原密码和新密码"})
            return
        if len(new_pwd) < 6:
            push({"t": "toast", "kind": "warn", "msg": "新密码至少 6 位"})
            return
        pend = S.get("acct_pwd_pending") or {}
        username = pend.get("username") or cfg.get("username") or ""
        base = (cfg.get("server") or "").rstrip("/")
        try:
            r = http_json(base + "/api/auth/change_password", timeout=15, method="POST",
                          headers={"Content-Type": "application/json"},
                          payload={"username": username,
                                   "old_password": old_pwd,
                                   "new_password": new_pwd})
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "error": str(e)}
        if not r or not r.get("ok"):
            msg = (r or {}).get("error") or "修改失败"
            push({"t": "toast", "kind": "err", "msg": "修改密码失败：" + msg})
            append_log("✕ 修改密码失败：%s" % msg)
            return
        append_log("✓ 已修改中控账号 %s 的密码" % username)
        # 改密后用新密码重新登录并完成绑定
        S["acct_pwd_pending"] = {}
        do_user_login(username, new_pwd)

    # ---------------- 退出 / 托盘 ----------------
    tray = TrayIcon(None, engine, q)
    tray_ok = [False]

    def real_quit():
        if quitting[0]:
            return
        quitting[0] = True
        push({"t": "pill", "text": "正在退出…", "kind": "warn"})
        append_log("⏻ 正在退出：停止挖矿内核…")
        tray.set_tip("扒皮矿工正在退出…")

        def work():
            ok = False
            disable_watchdog()      # 主动退出 ≠ 崩溃，先让看门狗别再拉起
            try:
                ok = engine.shutdown()
            except Exception as e:  # noqa: BLE001
                log_write("退出清理失败: %s" % e)
            q.put({"event": "quit_done", "ok": ok})
        threading.Thread(target=work, daemon=True).start()

    # ---------------- 事件泵（q → 出站推送） ----------------
    def handle_event(ev):
        kind = ev.get("event")
        if kind == "log":
            append_log(ev["msg"])
        elif kind == "latest_kernels":
            latest_meta.update(ev.get("catalog") or {})
            refresh_kernels()
            append_log("✓ 已获取中控内核版本：%s" % "、".join(
                "%s %s" % (KERNELS[k]["label"] if k in KERNELS else k,
                           (v or {}).get("version") or "?")
                for k, v in (ev.get("catalog") or {}).items()))
        elif kind == "refresh_kernels":
            refresh_kernels()
        elif kind == "cfg_sync":
            # 中控远程改了配置（换矿池/换内核）：同步本地 cfg/S/fields，
            # 避免本地界面仍显示旧值、下次保存把新配置覆盖回旧值
            changed = []
            if "kernel_dir" in ev:
                cfg["kernel_dir"] = ev["kernel_dir"]
                S["fields"]["kernel_dir"] = ev["kernel_dir"]
                changed.append("内核目录")
            if ev.get("kernel") and ev["kernel"] in KERNELS \
                    and ev["kernel"] != cfg.get("kernel"):
                cfg["kernel"] = ev["kernel"]
                S["kernel"] = ev["kernel"]
                changed.append("内核 %s" % KERNELS[ev["kernel"]]["label"])
                refresh_kchips()
            if ev.get("pool_url") and is_official_pool_url(ev["pool_url"]) \
                    and ev["pool_url"].strip().lower() != (cfg.get("pool_url") or "").strip().lower():
                nu = ev["pool_url"].strip().lower()
                cfg["pool_url"] = nu
                S["fields"]["pool_url"] = nu
                changed.append("矿池 %s" % pool_display(nu))
                bid = brand_id_of_url(nu)
                if bid != S["brand"]:
                    S["brand"] = bid
                    refresh_node_list(nu)
            if changed:
                persist_cfg()
                append_log("✓ 已同步运行配置：%s" % "、".join(changed))
        elif kind == "display_name":
            # 中控远程改名（R6 / D6）：静默同步到界面，不弹窗
            disp = str(ev.get("display_name") or "")
            S["fields"]["display_name"] = disp
            cfg["display_name"] = disp
            persist_cfg()
            push({"t": "display_name", "display_name": disp})
        elif kind == "acct_pwd_required":
            # 首次登录需修改初始密码：弹改密表单
            push({"t": "acct_pwd_required", "username": ev.get("username") or ""})
        elif kind == "_speedtest_apply":
            speedtest_apply()
        elif kind == "income_meta":
            update_income_ui(_rate_cache.get("rate"), _rate_cache.get("cny"))
        elif kind == "conflicts":
            conflict_items[:] = ev.get("items") or []
            if conflict_items:
                names = "、".join("%s（%s）" % (c["label"], c["name"])
                                  for c in conflict_items[:4])
                more = " 等 %d 个程序" % len(conflict_items) if len(conflict_items) > 4 else ""
                dup = any(c["kind"] == "dup" for c in conflict_items)
                txt = ("本机检测到%s%s 正在占用显卡，这会让算力明显低于正常水平。"
                       "是否关闭？" % (names, more)
                       + ("（其中包含重复运行的 BaPiMiner 实例，建议只保留一个）" if dup else ""))
                push({"t": "conflict", "on": True, "text": txt})
            else:
                push({"t": "conflict", "on": False, "text": ""})
        elif kind == "stats":
            push(metrics_from_stats(ev))
            update_income_ui(ev.get("income_rate"), ev.get("income_cny"),
                             ev.get("wallet"))
            if ev.get("gamemode"):
                gp = ev.get("game_proc")
                push({"t": "pill", "kind": "warn",
                      "text": "让卡中" + ("（%s）" % gp if gp else "")})
            elif not ev.get("miner_alive") and engine.state == "running":
                push({"t": "pill", "kind": "err", "text": "矿工未响应"})
            elif ev.get("miner_alive") and engine.state == "running":
                # 恢复分支：某次 API 轮询超时置红后必须拉回来，否则永远红着
                push({"t": "pill", "kind": "run", "text": "运行中"})
        elif kind == "gamemode":
            S["toggles"]["gamemode"] = bool(ev.get("enabled"))
            push({"t": "tg", "k": "gamemode", "v": bool(ev.get("enabled"))})
        elif kind == "error":
            append_log("错误: " + ev["msg"])
            push({"t": "pill", "kind": "err", "text": "出错"})
            set_running(False)
        elif kind == "stopped":
            set_running(False)
        elif kind == "tray_show":
            open_window()
        elif kind == "tray_start":
            on_start()
        elif kind == "tray_stop":
            on_stop()
        elif kind == "tray_quit":
            real_quit()
        elif kind == "quit_done":
            if not ev.get("ok"):
                append_log("⚠ 内核进程未能确认结束，请到任务管理器检查是否有 SRBMiner/bzminer 残留")
            else:
                append_log("✓ 挖矿内核已关闭，程序退出")
            try:
                set_running(False)
            except Exception:  # noqa: BLE001
                pass
            tray.stop()
            os._exit(0)   # HTTP 服务线程是 daemon，直接收摊

    def pump_loop():
        while not quitting[0]:
            try:
                ev = q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                handle_event(ev)
            except Exception as e:  # noqa: BLE001
                log_write("事件处理异常: %r / %s" % (ev, e))

    # ---------------- HTTP：静态页 + poll / action / boot ----------------
    web_dir = res_path("web")

    class UiHandler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=web_dir, **kw)

        def log_message(self, *a):  # 静默访问日志
            pass

    def _json_reply(h, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        h.send_response(code)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        h.wfile.write(body)

    def _is_ui(h):
        # 路径带随机 token：本机其他进程/网页无法猜测（防 CSRF/误触）
        return h.path.startswith("/" + _ui_token + "/")

    def ui_handler(h):
        p, _, qs = h.path[len(_ui_token) + 1:].partition("?")
        try:
            if p == "/api/boot" and h.command == "GET":
                _json_reply(h, boot_payload())
                return True
            if p == "/api/poll" and h.command == "GET":
                since = 0
                for kv in qs.split("&"):
                    if kv.startswith("since="):
                        try:
                            since = int(kv[6:])
                        except ValueError:
                            since = 0
                _json_reply(h, poll_outbox(since))
                return True
            if p == "/api/action" and h.command == "POST":
                n = int(h.headers.get("Content-Length") or 0)
                req = json.loads(h.rfile.read(n).decode("utf-8") or "{}")
                dispatch_action(str(req.get("op") or ""), req.get("args") or {})
                _json_reply(h, {"ok": True})
                return True
        except (BrokenPipeError, ConnectionResetError):
            return True
        except Exception as e:  # noqa: BLE001
            try:
                _json_reply(h, {"ok": False, "err": str(e)}, 500)
            except Exception:  # noqa: BLE001
                pass
            return True
        return False

    _orig_send_head = UiHandler.send_head

    def send_head(self):
        if _is_ui(self) and ui_handler(self):
            return None
        if _is_ui(self):
            self.path = self.path[len(_ui_token) + 1:] or "/index.html"
        return _orig_send_head(self)

    UiHandler.send_head = send_head
    UiHandler.do_POST = lambda h: ui_handler(h) or h.send_error(404)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), UiHandler)
    httpd.daemon_threads = True
    ui_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    ui_url = "http://127.0.0.1:%d/%s/index.html" % (ui_port, _ui_token)

    # ---------------- 动作分发（JS → Python） ----------------
    def dispatch_action(op, args):
        if op == "toggle_mining":
            on_pill()
        elif op == "set_toggle":
            set_toggle(args.get("key"), args.get("val"))
        elif op == "set_field":
            set_field(args.get("key"), args.get("val"))
        elif op == "user_login":
            do_user_login(args.get("username"), args.get("password"))
        elif op == "user_register":
            do_user_register(args.get("username"), args.get("password"))
        elif op == "user_logout":
            do_user_logout()
        elif op == "user_unbind":
            do_user_unbind()
        elif op == "user_change_password":
            do_user_change_password(args.get("old_password"),
                                    args.get("new_password"))
        elif op == "pick_kernel":
            pick_kernel(args.get("key"))
        elif op == "select_kernel":
            select_kernel(args.get("key"))
        elif op == "set_brand":
            api_set_brand(args.get("bid"))
        elif op == "pick_node":
            api_pick_node(args.get("url"))
        elif op == "speedtest":
            do_speedtest()
        elif op == "save":
            save_cfg()
        elif op == "clear_log":
            clear_log()
        elif op == "conflict_kill":
            on_kill_conflicts()
        elif op == "conflict_ignore":
            on_ignore_conflicts()
        elif op == "kernel_action":
            do_kernel_action(args.get("key"), bool(args.get("force")))
        elif op == "refresh_latest":
            refresh_latest()
        elif op == "open_dashboard":
            import webbrowser
            webbrowser.open((S["fields"]["server"].strip()
                             or SERVER_PRIMARY) + "/")
        elif op == "open_kernel_dir":
            # 打开「当前选定内核」的子目录（不是根目录：
            # 各内核以及其附属文件单独一个目录，加壳自校验不会误报「
            # 被篡改」）。根目录打开只让人看懂分子目录。
            root = S["fields"]["kernel_dir"].strip()
            kdir = kernel_dir_for(S["kernel"], root)
            d = kdir if (kdir and os.path.isdir(kdir)) else root
            if d and os.path.isdir(d):
                os.startfile(d)  # noqa: S606
            else:
                push({"t": "toast", "kind": "warn", "msg": "目录还不存在：%s" % d})
        elif op == "open_download":
            import webbrowser
            k = KERNELS.get(S["kernel"])
            if k:
                webbrowser.open(k["download"])
        elif op == "error":
            append_log("前端错误: %s" % args.get("msg"))
        elif op == "quit_now":
            real_quit()
        # 未知 op 静默忽略

    # ---------------- 开机全量快照（页面加载即拉） ----------------
    def boot_payload():
        raw_pool = S["fields"]["pool_url"]
        bad_pool = not is_official_pool_url(raw_pool)
        bid = brand_id_of_url(raw_pool)
        S["brand"] = bid
        nodes, tier = pool_candidates(bid)
        S["nodes"] = nodes
        S["shown"] = [shown_text(n) for n in nodes]
        b = pool_brand(bid)
        hidden = len(b["nodes"]) - len(nodes) if b else 0
        if bad_pool and nodes:
            S["fields"]["pool_url"] = node_url(nodes[0])
            hint = "⚠ 已关闭自定义矿池（原地址 %s 非官方节点），已切换为 %s，请保存后重启挖矿" % (
                raw_pool or "空", pool_display(S["fields"]["pool_url"]))
            hkind = "amb"
        else:
            hint = TIER_HINT[tier] + ("；已隐藏 %d 个海外节点" % hidden if hidden else "") + " · 已关闭自定义矿池"
            hkind = "grn" if tier in (REGION_CN, REGION_HMT) else "amb"
        running = is_mining()
        # 重开窗口时新页面拿不到历史推送，实时指标必须由快照直接带上
        st = dict(engine.stats or {})
        if st.get("gamemode"):
            gp = st.get("game_proc")
            pill = {"text": "让卡中" + ("（%s）" % gp if gp else ""), "kind": "warn"}
        elif running:
            pill = {"text": "运行中", "kind": "run"}
        else:
            pill = {"text": "已停止", "kind": "stop"}
        return {
            "version": CLIENT_VERSION,
            "page": os.environ.get("MINRIGS_PAGE") or "mine",
            "fields": dict(S["fields"]),
            "toggles": dict(S["toggles"]),
            "running": running,
            "pill": pill,
            "preset_games": list(dict.fromkeys(GAME_PROCESSES.values())),
            "logs": list(log_buf),
            "kchips": kchips_payload(),
            "pool": {"brands": [{"id": b_, "name": lbl} for lbl, b_ in brand_choices],
                     "brand": bid,
                     "nodes": [{"url": node_url(n), "label": shown_text(n)}
                               for n in nodes],
                     "node": S["fields"]["pool_url"],
                     "custom_visible": False,
                     "custom_value": "",
                     "hint": hint, "hint_kind": hkind,
                     "speed_disabled": False, "speed_label": "测速"},
            "kernel_rows": kernel_rows_payload(),
            # 没在挖矿时给空快照：避免把上一次运行残留的算力当成当前值显示
            "metrics": metrics_from_stats(st if running else {}),
            "income": income_payload(),
            "rig": {"wallet": short_addr(S["fields"]["wallet"]) or "未设置"},
            "acct": acct_payload(),
            "conflict": {"on": False, "text": ""},
            "poll_base": _ob_ver[0],
        }

    # ---------------- Edge app 窗口 ----------------
    # 「打开界面」的启动中状态：Edge app 窗口是异步创建的（点开后约 1~3 秒
    # 窗口才出现、标题才写上），这段窗口期里做「有没有窗口」的快照判断必然
    # 落空 -> 再次点击又去 Popen 一个 -> 桌面上就堆出一排一模一样的窗口。
    # 用这个状态把「已经在启动中」也算作「已有窗口」，杜绝重复发起。
    _ui_launch_ts = [0.0]
    # 冷启动期（Edge 进程刚拉起、窗口标题还没写上）内重复触发不再新开窗口。
    # 6 秒足够 Edge 建好窗口（实测 1~3 秒），又不会让用户「点一下没反应」。
    _UI_LAUNCH_COOLDOWN = 6.0

    def open_window():
        # 1) 已经有矿机端窗口 → 只保留一个，恢复并前置，绝不开新的
        wins = _find_app_windows()
        if wins:
            hwnd = wins[-1]
            if len(wins) > 1:
                _keep_only_one_app_window()
            try:
                u32 = ctypes.windll.user32
                u32.ShowWindow.argtypes = [_wt.HWND, ctypes.c_int]
                u32.ShowWindow.restype = _wt.BOOL
                u32.SetForegroundWindow.argtypes = [_wt.HWND]
                u32.SetForegroundWindow.restype = _wt.BOOL
                u32.ShowWindow(int(hwnd), 9)      # SW_RESTORE：最小化时还原
                u32.SetForegroundWindow(int(hwnd))
                log_write("调出界面：复用已有窗口（当前 %d 个）" % len(wins))
                return True
            except Exception as e:  # noqa: BLE001
                log_write("调出界面：复用失败(%r)，改为新开" % (e,))
        # 2) 正在启动中（窗口还没建出来）→ 不重复发起，交给已有的那次
        now = time.time()
        if _ui_launch_ts[0] and (now - _ui_launch_ts[0]) < _UI_LAUNCH_COOLDOWN:
            log_write("调出界面：窗口正在创建中，忽略本次重复触发")
            return True
        for cand in (
                os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                             r"Microsoft\Edge\Application\msedge.exe"),
                os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                             r"Microsoft\Edge\Application\msedge.exe")):
            if os.path.isfile(cand):
                try:
                    _ui_launch_ts[0] = now
                    # 注意：不能用 popen_hidden——SW_HIDE 会让 Edge 连窗口一起藏掉
                    subprocess.Popen(
                        [cand,
                         "--app=" + ui_url,
                         "--window-size=1240,960",
                         "--user-data-dir=" + os.path.join(BASE, "ui-profile"),
                         "--no-first-run", "--no-default-browser-check"],
                        cwd=BASE, close_fds=True)
                    log_write("调出界面：已启动 Edge app 窗口")
                    return True
                except Exception as e:  # noqa: BLE001
                    log_write("Edge app 启动失败: %s" % e)
                    break
        import webbrowser
        webbrowser.open(ui_url)     # 找不到 Edge：普通浏览器打开（功能等价）
        return True

    # ---------------- 引导序列 ----------------
    append_log("扒皮矿工已就绪 —— 填好钱包地址、选好矿池，点右上「开始挖矿」")
    refresh_kernels()
    refresh_kchips()
    _ok, _ver, _exe = kernel_installed(S["kernel"], S["fields"]["kernel_dir"])
    if _ok:
        append_log("内核 %s 已就绪%s" % (
            KERNELS[S["kernel"]]["label"], ("（v%s）" % _ver) if _ver else ""))
    else:
        append_log("首次使用：内核还没装，去「系统设置」点该内核的「安装」，"
                   "程序会自动从中控下载，不需要手动准备文件")

    threading.Thread(target=pump_loop, daemon=True).start()
    # 看门狗跟随两个自启开关：都关掉时不再注册，否则它会每 3 分钟
    # 把程序拉起来，用户「关了又自己开」的观感就来自这里。
    if cfg.get("autostart") or cfg.get("autostart_mining"):
        install_watchdog()
    else:
        remove_watchdog()

    # UI 窗口唯一性巡检：Edge app 窗口不受我们进程管辖，任何一次「打开界面」
    # 判定失手都会在桌面上多留一个窗口，用户看到的就是任务栏一排同名缩略图。
    # 这里每 20 秒扫一次，发现超过 1 个就收敛成 1 个（自愈，不依赖判定是否命中）。
    def ui_window_guard():
        ticks = 0
        while not quitting[0]:
            try:
                time.sleep(0.5)
                if quitting[0]:
                    return
                # 另一个实例双击启动时留下的信号 → 把界面叫回来（0.5s 内响应）
                if os.path.isfile(SHOW_SIGNAL):
                    try:
                        os.remove(SHOW_SIGNAL)
                    except OSError:
                        pass
                    log_write("收到「打开界面」请求（另一实例双击启动）")
                    open_window()
                ticks += 1
                if ticks % 40 == 0:          # 约每 20 秒收敛一次重复窗口
                    _keep_only_one_app_window()
            except Exception:  # noqa: BLE001
                pass
    threading.Thread(target=ui_window_guard, daemon=True).start()

    # ---------------- 同进程自检（托盘幂等） ----------------
    # 托盘「打开界面」必须幂等：点 N 次，桌面上只能有 1 个矿机端窗口。
    # 外部自动化（UIA / 物理点击 / PostMessage）在这台机上都无法可靠触发
    # 托盘回调（Win11 通知区是 XAML island，且跨进程消息被 UIPI 拦），
    # 所以在这里用「自己调自己」的方式做真实验证：代码路径、线程、权限
    # 全是生产环境的那一套。
    def _selftest_tray_idempotent(times=8, gap=2.5):
        try:
            gap = float(os.environ.get("BAPIMINER_SELFTEST_GAP") or gap)
            log_write("=== 托盘幂等自检开始（连调 %d 次，间隔 %.1fs）===" % (times, gap))
            counts = []
            for i in range(times):
                open_window()
                time.sleep(gap)
                n = len(_find_app_windows())
                counts.append(n)
                log_write("  自检 #%d -> 矿机端窗口数=%d" % (i + 1, n))
            log_write("=== 托盘幂等自检结果：%s ===" % (counts,))
            if all(c <= 1 for c in counts):
                log_write("托盘幂等自检 PASS：窗口数恒 <= 1")
            else:
                log_write("托盘幂等自检 FAIL：窗口堆叠 %s" % (counts,))
                _keep_only_one_app_window()
        except Exception as e:  # noqa: BLE001
            log_write("托盘幂等自检异常: %r" % e)

    if os.environ.get("BAPIMINER_SELFTEST_TRAY"):
        threading.Thread(target=_selftest_tray_idempotent, daemon=True).start()

    def boot_seq():
        time.sleep(2.0)
        refresh_income_async()
        if S["toggles"]["autostart_mining"] and cfg.get("wallet"):
            on_start()
        else:
            refresh_latest()
    threading.Thread(target=boot_seq, daemon=True).start()

    atexit.register(lambda: engine.shutdown(timeout=4))   # 进程异常退出也清内核
    tray_ok[0] = tray.start()
    # 升级替换收尾钩子：托盘图标 + UI 窗口都是独立资源，os._exit 带不走
    global _UI_TEARDOWN
    def _ui_teardown():
        try:
            tray.stop()
        except Exception:  # noqa: BLE001
            pass
        _close_app_windows()
    _UI_TEARDOWN = _ui_teardown
    if tray_ok[0]:
        append_log("托盘已就绪：关闭窗口挖矿继续，托盘「打开主界面」随时调出，"
                   "托盘右键「退出」才会真正退出")
    else:
        append_log("系统托盘不可用：请保持本窗口开启（关闭窗口不影响挖矿，但无法看到界面）")

    # 启动时先清孤儿 UI 窗口：能走到这里 = 单实例锁在我们手里，
    # 桌面上任何矿机端窗口都是已死实例的残留（显示停格页面的僵尸窗口），
    # 不清掉的话 open_window 会错误复用它，出现新旧两个窗口并存。
    _close_app_windows()
    # 同理清孤儿内核：升级 os._exit 跳过 atexit / 崩溃后被看门狗拉起时，
    # 上个实例的内核会变成没人管的孤儿继续占卡，杀掉后按配置重新拉起。
    kill_orphan_kernels()
    open_window()   # 启动即打开 UI 窗口

    # 自更新残留自愈：上次升级若中途断掉（替换脚本被杀/断电），会留下
    # .bak（旧版本副本）和 _update_client.bat（脚本本体）。新 exe 已在运行，可安全清掉。
    try:
        _bak = os.path.join(BASE, "BaPiMiner.exe.bak")
        if os.path.isfile(_bak):
            os.remove(_bak)
            log_write("清理升级残留：BaPiMiner.exe.bak")
    except OSError:
        pass
    try:
        _bat = os.path.join(BASE, UPDATE_BAT)
        if os.path.isfile(_bat):
            os.remove(_bat)
            log_write("清理升级残留：%s" % UPDATE_BAT)
    except OSError:
        pass
    try:
        if os.path.isfile(_UPDATE_LOCK_FILE):
            os.remove(_UPDATE_LOCK_FILE)
            log_write("清理升级残留：.update.lock")
    except OSError:
        pass
    try:
        _new = os.path.join(BASE, "BaPiMiner.exe.new.exe")
        if os.path.isfile(_new):
            os.remove(_new)
            log_write("清理升级残留：BaPiMiner.exe.new.exe")
    except OSError:
        pass

    log_write("GUI 就绪 v%s（Web UI @ 127.0.0.1:%d）" % (CLIENT_VERSION, ui_port))
    log_write("UI 调试地址（仅本机）: %s" % ui_url)

    # 客户端自更新看门狗：40 秒后首次检查，之后每 6 小时一次。
    # 定时刷新不可变快照；发布与读取持同一把锁，不能读到 clear/update 的中间态。
    watcher_cfg = {}
    watcher_cfg_lock = threading.Lock()

    def get_watcher_cfg():
        with watcher_cfg_lock:
            return dict(watcher_cfg)

    def _sync_watcher_cfg():
        nonlocal watcher_cfg
        if quitting[0]:
            return
        try:
            d = current_cfg()
        except Exception:  # noqa: BLE001
            d = None
        if d:
            with watcher_cfg_lock:
                watcher_cfg = d
        t = threading.Timer(5, _sync_watcher_cfg)
        t.daemon = True
        t.start()

    _sync_watcher_cfg()
    start_update_watcher(get_watcher_cfg,
                         emit=lambda **kw: q.put(kw),
                         update_client=engine.update_client)

    # 常驻：等待退出信号（quit_done 里 os._exit；外部 kill 走 atexit 兜底）
    while not quitting[0]:
        time.sleep(0.5)
    log_write("GUI 主循环结束（进程即将退出）")
    httpd.shutdown()
    try:
        tray.stop()
        engine.shutdown(timeout=6)
    except Exception as e:  # noqa: BLE001
        log_write("退出兜底失败: %s" % e)


# ---------------------------------------------------------------- 自检

def self_replace_main(old):
    """--self-replace <旧exe路径>：新版本进程自行完成最后替换。

    自己能运行到这一步 = 新文件完整且杀软已放行，此后只是「改名运行中的
    自己」（Windows 允许）+ 拉起正式路径，不再存在「启动刚被换入的 exe」
    这个 DLL 弹窗源头。等不到旧进程退出（60 秒）就放弃，避免误伤。
    """
    exe = sys.executable
    log_write("自替换开始：old=%s new=%s" % (old, exe))
    k32 = ctypes.windll.kernel32
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            h = k32.CreateMutexW(None, False, ctypes.c_wchar_p("Local\\BaPiMinerClient"))
            free = k32.GetLastError() != 183      # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            free = True
        if free:
            break
        time.sleep(0.5)
    else:
        log_write("自替换放弃：旧进程 60 秒内未退出")
        _update_lock_release()
        return 1
    try:
        if os.path.isfile(old):
            os.replace(old, old + ".bak")         # 回滚兜底
    except OSError as e:
        log_write("备份旧版失败（继续）: %s" % e)
    try:
        os.replace(exe, old)                      # 运行中的 exe 允许改名
    except OSError as e:
        log_write("自替换改名失败: %s" % e)
        # 关键兜底：旧版已被改名成 .bak，如果这里再失败，正式路径就空了，
        # 看门狗没东西可拉 → 机器永久离线（hl-3080 就是这么掉的）。
        try:
            if os.path.isfile(old + ".bak"):
                os.replace(old + ".bak", old)
                log_write("已把旧版改回 %s，看门狗将拉起旧版（升级失败但不停机）" % old)
        except OSError as e2:
            log_write("回滚旧版失败（需人工介入）: %s" % e2)
        _update_lock_release()
        return 1
    try:
        popen_hidden([old], cwd=os.path.dirname(old) or BASE, pipe_out=False)
    except Exception as e:  # noqa: BLE001
        log_write("自替换拉起新版失败: %s（看门狗将兜底）" % e)
        _update_lock_release()
        return 1
    log_write("自替换完成，已拉起 %s" % old)
    return 0


def selftest():
    # 打包成无控制台 exe 后被管道调用时，stdout 可能是 GBK 编码，统一转 UTF-8 防崩
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
    print("== BaPiMiner selftest ==")
    ok = True

    # 1) 命令组装
    for kernel, exe in [("SRBMiner-MULTI", "SRBMiner-MULTI.exe"), ("BzMiner", "bzminer.exe")]:
        d = os.path.join(BASE, "_fake_kernel")
        # 内核目录改成「每内核一个子目录」之后，夹具也必须放进子目录：
        # build_cmd 走的是 kernel_dir_for()，平铺的假 exe 它找不到。
        kd = kernel_dir_for(kernel, d)
        os.makedirs(kd, exist_ok=True)
        open(os.path.join(kd, exe), "w").close()
        try:
            e, args = build_cmd(kernel, d, "PRL (Pearl)",
                                "stratum+tcp://prl.kryptex.network:7048",
                                "prl123abcd", "rig01")
            print("[%s] OK  %s %s" % (kernel, os.path.basename(e), " ".join(args)))
        except ValueError as err:
            print("[%s] FAIL %s" % (kernel, err)); ok = False

    # 2) 解析器（SRBMiner 风格 / BzMiner 风格假报文）
    fake_srb = {"mining": {"total_hashrate": "324.5 TH/s",
                           "accepted_shares": 1200, "rejected_shares": 8,
                           "uptime": 3600, "algorithm": "pearlhash",
                           "pool": "stratum+tcp://prl.kryptex.network:7048"}}
    r1 = parse_miner("srbminer", fake_srb)
    assert abs(r1["ths"] - 324.5) < 0.01 and r1["accepted"] == 1200, r1
    print("[parse srbminer] OK ", r1)
    fake_bz = {"hashrate": {"total": 314000000000000.0},
               "devices": [{"accepted": 900}, {"accepted": 300}],
               "rejected": 5, "uptime": 120}
    r2 = parse_miner("bzminer", fake_bz)
    assert abs(r2["ths"] - 314.0) < 0.01 and r2["accepted"] == 1200, r2
    print("[parse bzminer] OK ", r2)

    # 3) 中控上报（如果本机 8099 在跑）
    try:
        resp = http_json("http://127.0.0.1:8099/api/report", timeout=8, method="POST", payload={
            "name": "SELFTEST", "token": "selftest-token", "hostname": "selftest",
            "gpus": [{"index": 0, "model": "NVIDIA GeForce RTX 4090", "temp": 74,
                      "util": 99, "mem_used": 21000, "mem_total": 24564,
                      "fan": 85, "power": 448}],
            "miners": [{"type": "srbminer", "alive": True, "ths": 324.5,
                        "accepted": 1200, "rejected": 8, "uptime": 3600,
                        "algo": "pearlhash", "pool": "prl.kryptex.network:7048"}],
        })
        print("[report] ", resp)
    except Exception as e:  # noqa: BLE001
        print("[report] 中控不可达（不影响使用）:", e)

    # 4) 收益估算（公式：总算力 × 全网均价 × 汇率）
    _saved = dict(_rate_cache)
    _rate_cache.update({"rate": 0.0331, "cny": 6.6629, "ts": time.time()})
    inc = estimate_income("NVIDIA GeForce RTX 5080 Laptop GPU", 137.0)
    ok_income = inc is not None and 25 <= inc <= 35
    print("[income] 137TH/s × 0.0331 × 6.6629 ->", ("¥%s/天" % inc) if inc else "收益率暂不可用",
          "| PASS" if ok_income else "| FAIL")
    _rate_cache.clear()
    _rate_cache.update(_saved)

    # 5) 游戏模式：进程枚举 + 名单匹配 + 命令状态机
    nproc = len(list_processes())
    print("[gamemode] 进程枚举 OK（当前 %d 个进程）" % nproc)
    assert nproc > 20, "实时进程枚举返回 %d 个（应为数百），PROCESSENTRY32W 结构体定义有误" % nproc
    gp, gl = find_game_process([], ["dota2.exe", "explorer.exe"])
    assert gp == "dota2.exe" and gl == "刀塔2", (gp, gl)
    gp2, gl2 = find_game_process(["mygame.exe"], ["chrome.exe", "MyGame.EXE"])
    assert gp2 == "mygame.exe" and gl2 == "mygame.exe", (gp2, gl2)
    gp3, _ = find_game_process([], ["chrome.exe", "code.exe"])
    assert gp3 is None, gp3
    print("[gamemode] 名单匹配 OK（预设命中 / 自定义命中 / 不误报）")
    eng = MiningEngine({"gamemode": True, "server": "", "token": "", "rig_name": "selftest"}, queue.Queue())
    ok_cmd, note = eng._handle_cmd("gamemode_off")
    assert ok_cmd and eng.cfg["gamemode"] is False, note
    ok_cmd, note = eng._handle_cmd("gamemode_on")
    assert ok_cmd and eng.cfg["gamemode"] is True, note
    eng.paused = True
    eng.remote_stop = False
    ok_cmd, note = eng._handle_cmd("gamemode_off")
    assert ok_cmd and eng.paused is False, "gamemode_off 应解除暂停"
    print("[gamemode] 命令状态机 OK ", note)

    # 6) 内核 zip 解压（模拟官方压缩包的顶层目录结构）
    import zipfile as _zf
    kd = os.path.join(BASE, "_fake_kernel")
    os.makedirs(kd, exist_ok=True)
    zpath = os.path.join(BASE, "_fake_kernel.zip")
    with _zf.ZipFile(zpath, "w") as z:
        z.writestr("SRBMiner-MULTI-2-9-0-x64/SRBMiner-MULTI.exe", "fakeexe")
        z.writestr("SRBMiner-MULTI-2-9-0-x64/kernel.cl", "fakecl")
    zerr = extract_kernel_zip(zpath, kd, "SRBMiner-MULTI.exe")
    assert zerr is None, zerr
    assert os.path.isfile(os.path.join(kd, "SRBMiner-MULTI.exe")), "解压后缺少 exe"
    os.remove(zpath)
    print("[kernel-zip] OK 顶层目录已剥离，exe 落到内核目录")

    # 7) 算力解析：总量优先、数组取最长窗口、每卡归位
    fake_real = {"algorithms": [{
        "algorithm": "pearlhash",
        "hashrate": {"total": [4.120e14, 4.185e14, 4.217e14],
                     "gpu": [[2.084e14, 2.091e14, 2.105e14],
                             [2.036e14, 2.094e14, 2.112e14]]},
        "shares": {"accepted": 42, "rejected": 1},
        "uptime": 900,
        "cpu": {"hashrate": [0.0, 0.0, 0.0]},
    }]}
    rr = parse_miner("srbminer", fake_real)
    assert abs(rr["ths"] - 421.7) < 0.01, rr        # 取 15 分钟窗口，不是 412 瞬时值
    gr = parse_gpu_rates(fake_real, 2)
    assert abs(gr[0] - 210.5) < 0.01 and abs(gr[1] - 211.2) < 0.01, gr
    print("[parse hashrate] OK 总量 %.1f TH/s（最长窗口），每卡 %s" % (rr["ths"], gr))

    # 7b) WildRig 0.51.x 真实 API 结构（线上实测快照，勿凭记忆改字段名）：
    #     results.shares_good 标量 = 有效份额；shares_accepted/rejected 是按连接下标的数组
    fake_wr = {
        "id": "", "worker_id": "rig01", "version": "0.51.7", "kind": "opencl",
        "ua": "WildRig/0.51.7W", "algo": "pearlhash", "donate_level": 0.0,
        "uptime": 30700,
        "hashrate": {"total": [137902240282313, 137953604194653, 137931017461396]},
        "hwmon": {"busID": [2], "temp": [75], "fan": [-1], "power": [149]},
        "results": {"diff_current": 0, "shares_good": 119,
                    "shares_accepted": [0], "shares_rejected": [0], "shares_ignored": [0],
                    "shares_total": 119, "avg_time": 257, "hashes_total": 0,
                    "best": [0] * 10, "error_log": []},
        "connection": {"pool": "pool.pearlhash.xyz:9000", "uptime": 30699,
                       "ping": 304, "failures": 0, "error_log": []},
    }
    rw = parse_miner("wildrig", fake_wr)
    assert rw["accepted"] == 119 and rw["rejected"] == 0, rw
    assert 137.0 < rw["ths"] < 139.0 and rw["uptime"] == 30700, rw
    assert rw["algo"] == "pearlhash" and rw["pool"] == "pool.pearlhash.xyz:9000", rw
    print("[parse wildrig] OK 有效 %d / 拒绝 %d，%.1f TH/s" % (rw["accepted"], rw["rejected"], rw["ths"]))
    # 多连接拒绝数要累加（数组口径）
    fake_wr2 = json.loads(json.dumps(fake_wr))
    fake_wr2["results"]["shares_rejected"] = [3, 1]
    rw2 = parse_miner("wildrig", fake_wr2)
    assert rw2["rejected"] == 4 and rw2["accepted"] == 119, rw2
    print("[parse wildrig] OK 拒绝数组合计 %d" % rw2["rejected"])

    # 8) 内核版本落地
    ver_dir = os.path.join(BASE, "_fake_ver")
    os.makedirs(ver_dir, exist_ok=True)
    save_kernel_version("SRBMiner-MULTI", ver_dir, "2.9.4", "srb.zip")
    assert kernel_local_version("SRBMiner-MULTI", ver_dir) == "2.9.4"
    print("[kernel-ver] OK 版本记录 v%s" % kernel_local_version("SRBMiner-MULTI", ver_dir))

    # 9) 其他挖矿程序 / 重复实例检测（注入进程表，不依赖真机）
    fake_procs = [
        {"pid": os.getpid(), "name": "miner_client.py", "path": ""},
        {"pid": 200, "name": "xmrig.exe", "path": r"C:\tools\xmrig.exe"},
        {"pid": 300, "name": "srbminer-multi.exe",
         "path": r"C:\BaPiMiner\kernels\SRBMiner-MULTI.exe"},
        {"pid": 400, "name": "chrome.exe", "path": r"C:\chrome.exe"},
        {"pid": 500, "name": "bapiminer.exe", "path": r"D:\other\BaPiMiner.exe"},
    ]
    cf = detect_conflicts([], [os.path.join(BASE, "kernels")], fake_procs)
    kinds = sorted((c["name"], c["kind"]) for c in cf)
    assert ("xmrig.exe", "miner") in kinds, kinds
    assert ("bapiminer.exe", "dup") in kinds, kinds
    assert not any(c["pid"] in (os.getpid(), 400) for c in cf), kinds
    print("[conflicts] OK 识别 %s（自身/无关进程已排除）" % kinds)

    # 10) 退出清理：关窗口/托盘退出必须把矿工进程真的结束，不能留在后台继续占卡
    eng2 = MiningEngine({"gamemode": False, "server": "", "token": "", "rig_name": "selftest2"},
                        queue.Queue())
    # 这里必须用「与产品无关」的常驻进程做靶子。
    # 原来写的是 sys.executable，源码运行时是 python.exe 没问题；一旦打包成 onefile，
    # sys.executable 就是 BaPiMiner.exe 本身 —— 于是自检会拉起一个真正的 GUI 实例
    #（可能还按 autostart_mining 开始挖矿），自检卡死、现场还多个窗口。
    _ping = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                         "System32", "ping.exe")
    kid = subprocess.Popen([_ping, "-n", "121", "127.0.0.1"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=0x08000000)
    eng2.proc = kid
    assert kid.poll() is None, "测试子进程没起来"
    eng2.shutdown(timeout=6)
    time.sleep(0.4)
    assert kid.poll() is not None, "shutdown 后矿工进程仍在运行（关闭不彻底）"
    assert eng2.proc is None, "shutdown 后应清空 proc 引用"
    print("[shutdown] OK 内核进程 PID %d 已结束（rc=%s）" % (kid.pid, kid.returncode))

    t_img = make_tray_image()
    if t_img is not None:
        print("[tray] OK 托盘图标 %dx%d（关闭=收起，托盘右键=真退出）" % t_img.size)
    else:
        print("[tray] SKIP 无 Pillow —— 关闭窗口降级为询问是否退出")

    print("== selftest", "PASSED ==" if ok else "FAILED ==")
    return 0 if ok else 1


def _real_exe_path_from_pending(exe):
    """由 *.new.exe 推导正式路径，避免把 BaPiMiner.exe.new.exe 拼成 .exe.exe。"""
    stem = exe[:-len(".new.exe")]
    return stem if stem.lower().endswith(".exe") else (stem + ".exe")


def install_self_if_pending():
    """当自己是以 .new.exe 身份运行时，把自己改名到正式路径并重启。

    正常升级由 --self-replace 负责；但如果那一步失败、看门狗兜底拉起了
    BaPiMiner.exe.new.exe，或者用户手动双击了它，就需要这里自我收尾，
    否则每次都要靠 .new.exe 跑，下次升级还会堆一层。
    """
    if not getattr(sys, "frozen", False):
        return False
    exe = os.path.abspath(sys.executable)
    if not exe.lower().endswith(".new.exe"):
        return False
    real = _real_exe_path_from_pending(exe)
    # 等可能还在退出的旧进程
    for _ in range(40):
        try:
            if not os.path.isfile(real):
                break
            with open(real, "ab"):
                pass
            break
        except OSError:
            time.sleep(0.5)
    try:
        if os.path.isfile(real):
            try:
                os.replace(real, real + ".bak")
            except OSError:
                pass
        os.replace(exe, real)
    except OSError as e:
        log_write("自我安装失败（继续以 .new.exe 运行）: %s" % e)
        return False
    log_write("已把自身安装到正式路径 %s，重新拉起" % real)
    try:
        popen_hidden([real], cwd=os.path.dirname(real) or BASE, pipe_out=False)
    except Exception as e:  # noqa: BLE001
        log_write("拉起正式版失败: %s" % e)
        return False
    return True


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--self-replace" in sys.argv:
        i = sys.argv.index("--self-replace")
        old = sys.argv[i + 1] if len(sys.argv) > i + 1 else ""
        sys.exit(self_replace_main(old) if old else 1)
    # 以 .new.exe 身份被启动（看门狗兜底/手动双击）→ 自我安装并重启
    if install_self_if_pending():
        sys.exit(0)
    if "--tkcheck" in sys.argv or "--webcheck" in sys.argv:
        ok = os.path.isfile(res_path(os.path.join("web", "index.html"))) or \
            os.path.isfile(os.path.join(BASE, "web", "index.html"))
        print("webcheck", "OK web/index.html 就绪" if ok else "FAIL 缺少 web/index.html")
        sys.exit(0 if ok else 1)
    try:
        run_gui()
    except SystemExit:
        raise
    except Exception:
        # --noconsole 打包下 stderr 是黑洞，GUI 崩了必须留痕到 client.log
        import traceback
        log_write("✕ GUI 异常退出:\n" + traceback.format_exc())
