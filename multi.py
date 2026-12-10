"""
multi.py - 多门课批量刷（一次登录，自动串行刷完，全程无人值守）

为什么是「串行」而不是「并发」——三条硬约束，不是偷懒：
  1) 平台单会话：同一账号在别处登录，会把这里的 token 顶掉（README「常见问题」已写明）。
     开两个进程各登录一次，等于两个进程互相踢，最后两个都在 401 重登死循环。
  2) 服务端按账号记录「当前学习位置」lastChapter + 视频锁：
     auto_player 刷下一个视频前要先用 _end_video 结束上一个锁定的视频。
     两个进程同时刷两门课时，A 切到视频 X、B 切到视频 Y，A 后面的上报会被算到 Y 上，
     或者直接失败，两边进度都乱。
  3) 上报本身就是「30 秒一帧、间隔 30 秒」按真实时间走的，并发省不了任何时间。

所以本文件做的是：登录一次 → 依次处理多门课（每门都是断点续学、已完成自动跳过）。
等价于「把 main.py 里选课那一步自动化，并循环 N 门」。

用法（最常用的是第一种，跑起来照提示输数字就行）：
    python multi.py                    # 列课程 → 你输序号排顺序 → 确认开刷
    python multi.py --list             # 只列课程和各门进度，不刷
    python multi.py --index 3,1,2      # 不进交互，直接按 3→1→2 的顺序刷
    python multi.py --index 2 --dry-run  # 只算这一门要多久，不发请求
    python multi.py --list --reuse-only  # 刷课进行中查进度：只复用会话、绝不重登，
                                         # 不会把正在刷课的那个窗口顶下线
    python multi.py --max 2            # 按顺序刷，但最多刷 2 门

交互时：
    序号用逗号分隔，**按输入顺序执行**（3,1,2 就是先第 3 门、再第 1 门、最后第 2 门）；
    直接回车 = 全部未完成的课；q = 退出；确认那一步按 Enter 才开始，输 n 可重选。

退出码：0 全部正常；1 有课程失败；2 参数/登录问题
"""

import argparse
import atexit
import inspect
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from login import BeeLineAuth
from auto_player import AutoPlayer
from course_fetcher import CourseFetcher

# Windows 下 stdout 被管道接走时 Python 会用 GBK，中文/emoji 直接 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
SESSION_FILE = os.path.join(BASE_DIR, "session.json")
LOCK_FILE = os.path.join(BASE_DIR, ".multi.lock")
STAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
# 日志/汇总统一放 日志\ 子目录，根目录只留脚本和配置（不然几十个 batch_*.log 会糊满面）
LOG_DIR = os.path.join(BASE_DIR, "日志")
LOG_FILE = os.path.join(LOG_DIR, "batch_%s.log" % STAMP)
SUMMARY_FILE = os.path.join(LOG_DIR, "batch_summary_%s.txt" % STAMP)

logger = logging.getLogger("multi")
logger.setLevel(logging.INFO)
logger.addHandler(logging.NullHandler())


def setup_logging(write_file: bool = True):
    """真正开跑时才建日志文件，并且要配 **根 logger**。

    踩过的坑：只给 `multi` 这个 logger 加 handler 是没用的——
    刷课的每条进度（▶️ 标题、123/600s (20.5%)）都是 auto_player 模块里的
    logging.getLogger(__name__) 打的，它们只往根 logger 冒泡。根 logger 没 handler，
    INFO 就直接被丢掉，于是"开始刷课"之后一片安静，像卡死了。
    main.py 用的是 logging.basicConfig（配根），所以那边一直正常。

    write_file=False 时只输出到屏幕（--no-log：只读检查用，不产生日志垃圾）。
    """
    root = logging.getLogger()
    if getattr(root, "_multi_logging_ready", False):
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    if write_file:
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except Exception:
            pass
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    root._multi_logging_ready = True


# ---------------------------------------------------------------------------
# 配置与登录
# ---------------------------------------------------------------------------
def load_config() -> Dict:
    cfg = {
        "username": "",
        "password": "",
        "report_interval": 30,
        "random_delay": True,
        "skip_completed": True,
        "teachingClassId": "",
        "teachingCourseId": "",
        "userSsoId": "",
    }
    env_map = {
        "BEELINE_USERNAME": "username",
        "BEELINE_PASSWORD": "password",
        "BEELINE_CLASS_ID": "teachingClassId",
        "BEELINE_COURSE_ID": "teachingCourseId",
        "BEELINE_SSO_ID": "userSsoId",
    }
    for env_var, key in env_map.items():
        v = os.environ.get(env_var)
        if v:
            cfg[key] = v
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            logger.warning("读取 config.json 失败（忽略）: %s", e)
    return cfg


def save_config(cfg: Dict):
    """只回写账号密码，不动课程选择（自动选课由本文件负责）"""
    try:
        data = {}
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        data["username"] = cfg.get("username", "")
        data["password"] = cfg.get("password", "")
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("保存 config.json 失败（不影响本次运行）: %s", e)


def ensure_login(cfg: Dict, reuse_only: bool = False) -> Optional[BeeLineAuth]:
    auth = BeeLineAuth()
    if auth.load_session(SESSION_FILE):
        logger.info("✅ 复用已保存的会话（session.json）")
        return auth

    if reuse_only:
        logger.error("❌ session.json 不存在或已失效；--reuse-only 模式下不会重新登录"
                     "（重新登录会把正在刷课的那个窗口顶下线，它就开始 401 重登）。"
                     "等刷课结束后再用，或去掉 --reuse-only。")
        return None

    username = (cfg.get("username") or "").strip()
    password = (cfg.get("password") or "").strip()
    if not username or not password:
        if not (sys.stdin and sys.stdin.isatty()):
            logger.error("没有可用凭据：请先跑一次 main.py 生成 config.json，"
                         "或设置环境变量 BEELINE_USERNAME / BEELINE_PASSWORD")
            return None
        username = username or input("用户名: ").strip()
        password = password or input("密码: ").strip()
        if not username or not password:
            logger.error("账号或密码为空")
            return None

    ok, msg = auth.login(username, password)
    if not ok:
        logger.error("❌ 登录失败: %s", msg)
        return None
    logger.info("✅ 登录成功")
    cfg["username"], cfg["password"] = username, password
    save_config(cfg)
    try:
        auth.save_session(SESSION_FILE)
    except Exception as e:
        logger.warning("保存会话失败（不影响本次运行）: %s", e)
    return auth


def make_relogin(auth: BeeLineAuth, cfg: Dict):
    """token 被顶掉（401）时用保存的账号密码重登；多个 player 共用同一个回调"""
    def relogin() -> bool:
        uname = cfg.get("username", "")
        pwd = cfg.get("password", "")
        if not uname or not pwd:
            logger.error("没有保存账号密码，无法自动重新登录")
            return False
        for attempt in range(1, 4):
            ok, msg = auth.login(uname, pwd)
            if ok:
                try:
                    auth.save_session(SESSION_FILE)
                except Exception:
                    pass
                logger.info("✅ 已自动重新登录")
                return True
            logger.warning("自动重新登录失败(%d/3): %s", attempt, msg)
            if any(k in str(msg) for k in ("频繁", "稍后", "验证码")):
                wait = 60 * attempt
                logger.info("等待 %d 秒后重试...", wait)
                time.sleep(wait)
            else:
                break
        return False
    return relogin


# ---------------------------------------------------------------------------
# 课程计划
# ---------------------------------------------------------------------------
def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d小时%02d分" % (h, m)
    if m:
        return "%d分%02d秒" % (m, s)
    return "%d秒" % s


def parse_indexes(raw: str, total: int) -> Optional[List[int]]:
    """解析「8,4」这类输入：半角/全角逗号、分号、顿号、空格都当分隔符，顺序保留。"""
    out = []
    for part in re.split(r"[,，;；、\s]+", (raw or "").strip()):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            print("序号只能写数字，收到：%s" % part)
            return None
        i = int(part)
        if i < 1 or i > total:
            print("序号超出范围（1-%d）：%d" % (total, i))
            return None
        if i not in out:
            out.append(i)
    return out


def scan_courses(fetcher: CourseFetcher, courses) -> List[Dict]:
    """逐门读章节树，算出「视频 已完成/总数」和「还剩多少秒」。

    为什么必须逐门读而不能用 courseStatus：平台里「课程状态=已完成」和
    「视频全看完」是两回事——很多课视频都 40/40 了，courseStatus 还是 1（学习中），
    只看 courseStatus 会把已经刷完的课又排进计划，白等一轮。
    """
    records = []
    total_n = len(courses)
    tty = bool(sys.stdout and sys.stdout.isatty())
    for i, c in enumerate(courses, 1):
        if tty:
            # 一行原地刷新，别刷 23 行日志
            print("\r  读取进度 %d/%d  %-36s" % (i, total_n, (c.course_name or "")[:36]),
                  end="", flush=True)
        try:
            remain, total_v, done_v = estimate_remaining(fetcher, c.class_id)
            records.append({"idx": i, "course": c, "remain": remain,
                            "total": total_v, "done": done_v, "ok": True})
        except Exception as e:
            if tty:
                print()
            print("       ⚠️ %s 读不到章节：%s" % ((c.course_name or "")[:20], e))
            records.append({"idx": i, "course": c, "remain": None,
                            "total": 0, "done": 0, "ok": False})
    if tty:
        print("\r" + " " * 78 + "\r", end="")   # 擦掉进度行
    return records


def build_plan(records: List[Dict], picked: Optional[List[int]], include_done: bool = False) -> List[Dict]:
    """决定刷哪些、按什么顺序。

    picked 有值 → 严格按用户给的顺序（哪怕这门已完成，也照排，执行时会跳过）
    picked 为空 → 自动排除「已经没剩东西」的课（remain == 0 / 视频全完成）
    include_done=True（--all）→ 连已完成的也排进去
    """
    if picked:
        by_idx = {r["idx"]: r for r in records}
        return [by_idx[i] for i in picked if i in by_idx]
    if include_done:
        return list(records)
    out = []
    for r in records:
        if r["remain"] is None:          # 读取失败的保留，别静默丢掉
            out.append(r)
        elif r["remain"] > 0:
            out.append(r)
    return out


TOPUP_EPS = 2.0      # 「补时长」容差：差 2 秒以内当作已报满，免得为 1 秒反复折腾


def estimate_remaining(fetcher: CourseFetcher, class_id: str) -> Tuple[float, int, int]:
    """估算这门课还要多久（秒），以及 (总视频数, 已完成数)

    只算 status 未完成的视频：平台把 status=2 视为"已完成"，
    而且实测**不再接受对这类视频的进度上报**（2026-12-10：给 status=2 的视频补报
    974/974，接口回 data=2，但 studyTime 仍是 946，一格没动），所以时长零头补不了。
    """
    chapters = fetcher.fetch_chapters(class_id)
    if not chapters:
        raise RuntimeError("章节列表为空")
    remain = 0.0
    total = done = 0
    for ch in chapters:
        for v in ch.children:
            total += 1
            if v.is_completed:
                done += 1
                continue
            left = float(v.total_time or 0) - float(v.study_time or 0)
            if left > TOPUP_EPS:
                remain += left
    if total == 0:
        raise RuntimeError("没解析到视频节点")
    return remain, total, done


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 单实例锁：同一目录只允许一个 multi.py 真正刷课
#   教训（2026-12-10）：同时开两个窗口刷同一账号，两个进程会互相把对方的
#   "当前视频"切走，平台就回「本次学习记录未能通过校验，请刷新页面后从上次
#   进度继续学习」，结果两边都刷不动，还各自把视频撂在半路。
# ---------------------------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    """这个进程号现在是否还活着（跨平台，不依赖 psutil）"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return True   # 判断不了就当它在跑，宁可拦一下也别互踩
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock(force: bool = False):
    """拿单实例锁。返回 (ok, 说明)。force=True 时忽略已有锁。"""
    try:
        if os.path.exists(LOCK_FILE):
            info = {}
            try:
                with open(LOCK_FILE, "r", encoding="utf-8") as f:
                    info = json.load(f) or {}
            except Exception:
                info = {}
            other = info.get("pid")
            try:
                other = int(other) if other else 0
            except (TypeError, ValueError):
                other = 0
            if other and other != os.getpid() and not force:
                if _pid_alive(other):
                    return False, (
                        "已经有一个 multi.py 在跑（PID %d，启动于 %s）。\n"
                        "  同一账号同时开两个会互相切走对方的视频，平台会回"
                        "「本次学习记录未能通过校验」。\n"
                        "  处理：把那个窗口关掉再重试；确认它已经不在就再加 --force 强开。"
                        % (other, info.get("started", "?")))
                print("⚠️ 发现上次残留的锁（PID %d 已不在），自动清理" % other)
            os.remove(LOCK_FILE)

        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "pid": os.getpid(),
                "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                "cwd": BASE_DIR,
            }, f, ensure_ascii=False)
        return True, ""
    except Exception as e:
        print("⚠️ 单实例锁创建失败（不影响本次运行）: %s" % e)
        return True, ""


def release_lock():
    """只删自己写的锁，别把别人的删掉"""
    try:
        if not os.path.exists(LOCK_FILE):
            return
        with open(LOCK_FILE, "r", encoding="utf-8") as f:
            info = json.load(f) or {}
        if int(info.get("pid") or 0) == os.getpid():
            os.remove(LOCK_FILE)
    except Exception:
        pass


def _looks_like_indexes(text: str) -> bool:
    """判断这串输入是不是"课程序号"（8,4 / 8，4 / 8 4 都算）"""
    return bool(re.fullmatch(r"[0-9\s,，;；、]+", text or ""))


def decide_confirm(text: str, total: int) -> Tuple[str, Optional[List[int]]]:
    """解析确认那一步的输入。返回 (动作, 序号列表)：

    start    = 空回车，按当前计划开刷
    quit     = q
    reselect = n，回到序号提示重选
    replan   = 直接输了序号（如 8,4），按新顺序重排
    retry    = 看不懂，重问（绝不默认开刷）
    """
    ans = (text or "").strip()
    low = ans.lower()
    if low in ("q", "quit", "exit"):
        return "quit", None
    if not ans:
        return "start", None
    if low in ("n", "no"):
        return "reselect", None
    if _looks_like_indexes(ans):
        picked = parse_indexes(ans, total)
        if picked:
            return "replan", picked
        return "retry", None
    return "retry", None


def interactive_pick(records) -> Optional[List[int]]:
    """跑起来先列课，让用户直接输数字排顺序。
    返回 [] = 全部还有内容要刷的课；返回 None = 退出；返回列表 = 按这个顺序刷。
    """
    total = len(records)
    while True:
        print("")
        print("👉 输入要刷的课程序号（就是上面方括号里的数字），逗号分隔，**按你输入的顺序执行**")
        print("   例：8,7  →  先刷 [8] 那门，再刷 [7] 那门（可以跳着输，比如只刷 [15]）")
        print("   直接回车 = 全部还有内容要刷的课（已刷完的会自动跳过） ；  q = 退出")
        try:
            raw = input("序号: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            return None
        if raw.lower() in ("q", "quit", "exit"):
            return None
        if not raw:
            return []
        picked = parse_indexes(raw, total)
        if picked:
            return picked
        # 解析失败（parse_indexes 已经打印原因），再问一次


def make_player(auth: BeeLineAuth, cfg: Dict, course, args, relogin) -> AutoPlayer:
    """两个流传版本的 AutoPlayer 签名不同，按实际签名传参，避免直接拷过去就报错：
       - 仓库版   __init__(session, class_id, course_id, sso_id, debug=False, relogin=None)
                  上报间隔读 self.REPORT_INTERVAL
       - 本地增强版 __init__(..., relogin=None, interval=None)
                  上报间隔读 self.interval（REPORT_INTERVAL 已不参与）
    """
    sig = inspect.signature(AutoPlayer.__init__).parameters
    kwargs = {
        "session": auth.get_session(),
        "class_id": course.class_id,
        "course_id": course.course_id,
        "sso_id": cfg.get("userSsoId", "") or "",
        "debug": args.debug,
    }
    if "relogin" in sig:
        kwargs["relogin"] = relogin
    if "interval" in sig:
        kwargs["interval"] = args.interval

    player = AutoPlayer(**kwargs)
    player.STEP_SIZE = args.step
    if hasattr(player, "interval"):
        player.interval = args.interval
    else:
        player.REPORT_INTERVAL = args.interval
    return player


def run_course(auth: BeeLineAuth, cfg: Dict, course, args, relogin) -> Dict:
    player = make_player(auth, cfg, course, args, relogin)

    if not player.enter_class():
        logger.error("❌ 进入课程失败：%s", course.course_name)
        return {"ok": False, "stats": {}, "reason": "进入课程失败"}

    stats = player.complete_all_videos(skip_completed=not args.redo)
    return {"ok": True, "stats": stats, "reason": ""}


# ---------------------------------------------------------------------------
# 失败重试 / 断网熔断
#   实况（2026-12-10 夜）：网络抖了 15 次（DNS 解析失败、读超时、连接被重置），
#   而上游逻辑是「上报失败就放弃这个视频、跳到下一个」，于是 15 个视频被撂在半路，
#   合计约 2.1 小时的进度没上报。更糟的是断网那几十秒里，它会飞快地把后面的视频
#   逐个"失败"过去（日志里 03:08–03:09、06:53–06:54 就是两组连续失败）。
#   所以这里加两层：① 网络不通就先等它恢复；② 有失败就把这门课重跑一轮（断点续学）。
# ---------------------------------------------------------------------------
BEELINE_HOST = "www.beeline-ai.com"


def network_ok(timeout: float = 5.0) -> bool:
    """能连上 443 就算通（DNS + TCP 一起验，比 requests 超时更快、更明确）"""
    try:
        import socket
        with socket.create_connection((BEELINE_HOST, 443), timeout=timeout):
            return True
    except OSError:
        return False


def wait_network(max_wait: int = 900, poll: int = 15) -> bool:
    """网络断了就等着，最多等 max_wait 秒；恢复了返回 True"""
    if network_ok():
        return True
    print("   📴 网络不通（DNS 解析或连不上 %s），暂停等待恢复（最多 %d 分钟，每 %d 秒探一次）..."
          % (BEELINE_HOST, max_wait // 60, poll))
    t0 = time.time()
    while time.time() - t0 < max_wait:
        time.sleep(poll)
        if network_ok():
            print("   📶 网络已恢复（等了约 %d 秒），继续" % int(time.time() - t0))
            return True
    print("   ⚠️ 等了 %d 分钟网络仍未恢复" % (max_wait // 60))
    return False


def retry_pause(failed: int, attempt: int, base: int) -> int:
    """决定重试前歇多久：零星失败歇 30 秒；大批失败（≥3）按 base 翻倍，封顶 30 分钟"""
    if failed < 3:
        return 30
    return int(min(base * (2 ** max(0, attempt - 1)), 1800))


def run_course_with_retry(auth: BeeLineAuth, cfg: Dict, course, args, relogin,
                          order: int = 1, total: int = 1) -> Dict:
    """跑一门课；有视频上报失败就重跑这门（只补没走完的），最多 --retry 轮"""
    attempts = 0
    completed_sum = 0
    skipped_max = 0
    last = {}
    started = time.time()
    while True:
        attempts += 1
        if attempts > 1:
            print("\n▶️  [%d/%d] %s —— 第 %d 轮补刷（断点续学，只补没走完的）"
                  % (order, total, course.course_name, attempts))
        r = run_course(auth, cfg, course, args, relogin)
        st = r.get("stats") or {}
        completed_sum += st.get("completed_videos", 0) or 0
        # 跳过数不能累加：上一轮补完的视频，这一轮又会算进"跳过"，累加会翻倍
        skipped_max = max(skipped_max, st.get("skipped_videos", 0) or 0)
        last = r
        failed = st.get("failed_videos", 0) or 0
        if r.get("ok") and failed == 0:
            break
        if attempts > args.retry:
            if failed:
                print("   ⚠️ 已重试 %d 轮，仍有 %d 个视频没上报成功；先跳过本门（下次运行会从断点续）"
                      % (args.retry, failed))
            break
        # 先确认网络（断网时别急着重试，白耗）
        wait_network(max_wait=args.wait_network)
        pause = retry_pause(failed, attempts, args.breaker_wait)
        print("   🔁 本轮有 %d 个视频没上报成功，%d 秒后重试本门" % (failed, pause))
        time.sleep(pause)

    last_stats = last.get("stats") or {}
    return {
        "ok": bool(last.get("ok")),
        "reason": last.get("reason", ""),
        "attempts": attempts,
        "stats": {
            "total_videos": last_stats.get("total_videos", 0),
            "completed_videos": completed_sum,
            "skipped_videos": skipped_max,
            "failed_videos": last_stats.get("failed_videos", 0),
        },
        "elapsed": time.time() - started,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="芯位平台多课批量刷：跑起来先列课程，你输数字排顺序，然后自动一门接一门刷完",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  python multi.py               ← 最常用：列课 → 输序号 → 开刷\n"
               "  python multi.py --list        只看课程和进度\n"
               "  python multi.py --index 3,1,2 直接按 3→1→2 顺序刷，不进交互\n"
               "  python multi.py --index 2 --dry-run  只算这门要多久\n",
    )
    parser.add_argument("--list", action="store_true", help="只列还要刷的课程与进度（加 --all 才显示已刷完的）")
    parser.add_argument("--index", help="直接指定顺序，逗号分隔，如 3,1,2（按输入顺序执行；不填则交互询问）")
    parser.add_argument("--all", action="store_true", help="连已完成的课程也列入（已完成视频仍跳过）")
    parser.add_argument("--redo", action="store_true", help="不跳过已完成的视频（慎用，会重刷）")

    parser.add_argument("--max", type=int, default=0, help="本次最多刷几门（0=不限）")
    parser.add_argument("--interval", type=int, default=0, help="上报间隔秒数，默认沿用 config.json(30)")
    parser.add_argument("--step", type=int, default=30, help="每次上报的步长秒数，默认 30")
    parser.add_argument("--sleep", type=float, default=5.0, help="两门课之间休息秒数，默认 5")
    parser.add_argument("--retry", type=int, default=2,
                        help="同一门课最多重刷几轮来补失败视频，默认 2（0=不重试）")
    parser.add_argument("--breaker-wait", type=int, default=300,
                        help="一轮里失败≥3 时，重试前歇的秒数基数（会翻倍，封顶 30 分钟），默认 300")
    parser.add_argument("--wait-network", type=int, default=900,
                        help="断网时最多等多久（秒），默认 900（15 分钟）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划与耗时预估，不发刷课请求")
    parser.add_argument("--reuse-only", action="store_true",
                        help="只复用 session.json，绝不重新登录（用来在刷课进行中安全地看进度，不会顶掉刷课窗口）")
    parser.add_argument("--no-log", action="store_true",
                        help="不写日志文件，只输出到屏幕（只读检查用，避免产生 batch_*.log 垃圾）")
    parser.add_argument("--debug", action="store_true", help="打印详细发包日志")
    parser.add_argument("--force", action="store_true",
                        help="无视单实例锁强行启动（只在确认另一个窗口已经真没了时用）")
    args = parser.parse_args()

    if args.interval <= 0:
        args.interval = 30

    # 只读用法（--list / --dry-run）不占锁：这样刷课进行中可以另开窗口查进度
    if not args.list and not args.dry_run:
        ok, why = acquire_lock(force=args.force)
        if not ok:
            print("\n❌ 拒绝启动：\n  " + why)
            return 3
        atexit.register(release_lock)
        print("🔒 已获得单实例锁（本窗口 PID %d）" % os.getpid())

    setup_logging(write_file=not getattr(args, 'no_log', False))

    cfg = load_config()
    auth = ensure_login(cfg, reuse_only=args.reuse_only)
    if auth is None:
        return 2

    fetcher = CourseFetcher(auth.get_session())
    courses = fetcher.fetch_course_list()
    if not courses:
        logger.error("❌ 没有取到课程列表（可能是接口改版，或账号下确实没有课程）")
        return 2

    # ---- 逐门读进度（决定哪些课还有得刷，光看 courseStatus 不可靠）----
    print("\n📡 正在读取 %d 门课的视频进度..." % len(courses))
    records = scan_courses(fetcher, courses)

    # ---- 列表：默认只显示「还要刷」的，已刷完的折成一行统计 ----
    todo_idx = {r["idx"] for r in records if r["remain"] is None or (r["remain"] or 0) > 0}
    todo = [r for r in records if r["idx"] in todo_idx]
    finished = [r for r in records if r["idx"] not in todo_idx]
    show = records if args.all else todo

    print("\n%s" % ("=" * 72))
    if args.all:
        print("📚 全部课程（共 %d 门，含已刷完）" % len(records))
    else:
        print("📚 还要刷的课程（共 %d 门）" % len(todo))
    print("=" * 72)
    if not show:
        print("🎉 全部课程的视频都已看完，没有要刷的内容")
    for r in show:
        c = r["course"]
        if not r["ok"]:
            mark, extra = "⚠️", "进度读取失败"
        elif (r["remain"] or 0) <= 0:
            mark, extra = "✅", "视频 %d/%d 已看完" % (r["done"], r["total"])
        else:
            mark, extra = "📖", "视频 %d/%d，还需 %s" % (r["done"], r["total"], fmt_duration(r["remain"]))
        print("[%2d] %s %-30s %s" % (r["idx"], mark, (c.course_name or "")[:30], extra))
    print("=" * 72)
    if args.all:
        print("共 %d 门：%d 门还要刷，%d 门已刷完" % (len(records), len(todo), len(finished)))
    else:
        print("另外 %d 门已刷完，没列出来（想看全部加 --all）" % len(finished))
    print("=" * 72)

    if args.list:
        return 0

    # ---- 选课：--index 直接给；否则终端里交互问；都没有就取全部待刷 ----
    interactive = False
    picked: Optional[List[int]] = None
    if args.index:
        # 【修 bug】重构 build_plan 后这里一度漏了这步，导致 --index 传了也不生效、
        # 顺序也不按输入走（实测 --index 12,15,7,8 仍按 7,8,12,15 执行）
        picked = parse_indexes(args.index, len(records))
        if not picked:
            print("--index 里的序号无效，已退出")
            return 2
    elif sys.stdin and sys.stdin.isatty():
        interactive = True
        picked = interactive_pick(records)
        if picked is None:
            print("已退出。")
            return 0

    while True:
        # ---- 计划：严格按用户给的顺序；没给就自动排除已刷完的 ----
        plan = build_plan(records, picked, include_done=args.all)
        if not plan:
            print("\n✅ 这些课都已经刷完了，没有要处理的内容（加 --all 可以把已完成的也排进来）")
            return 0
        if args.max and len(plan) > args.max:
            logger.info("按 --max 只保留前 %d 门", args.max)
            plan = plan[: args.max]

        total_remain = sum((r["remain"] or 0) for r in plan)
        pending_in_plan = sum(1 for r in plan if (r["remain"] or 0) > 0)

        print("\n🗂️  执行顺序（串行，共 %d 门，其中 %d 门有内容可刷）" % (len(plan), pending_in_plan))
        print("-" * 72)
        for i, r in enumerate(plan, 1):
            c = r["course"]
            if not r["ok"]:
                tail = "进度读取失败，仍会尝试"
            elif (r["remain"] or 0) <= 0:
                tail = "视频 %d/%d 已看完 —— 跑到了会自动跳过" % (r["done"], r["total"])
            else:
                tail = "视频 %d/%d，预计还需 %s" % (r["done"], r["total"], fmt_duration(r["remain"]))
            print(" %d. [%2d] %-24s %s" % (i, r["idx"], (c.course_name or "")[:24], tail))
        print("-" * 72)
        print("⏱️  合计预计耗时：%s（按 1 倍速、间隔 %d 秒估算）" % (fmt_duration(total_remain), args.interval))
        print("    期间电脑不能睡眠、窗口不能关；中断也没关系，下次运行会从断点继续。")
        print("-" * 72)

        if args.dry_run:
            print("🔍 --dry-run：只做预估，未发送任何刷课请求。")
            return 0

        if total_remain <= 0:
            print("\n✅ 这些课的视频都已看完，没有要刷的内容")
            return 0

        if not interactive:
            break

        # 交互模式下确认一次（毕竟要挂好几个小时）
        try:
            ans = input("👉 按 Enter 开始刷；也可以直接输序号重排（如 8,4）；n 重选；q 退出: ")
        except (EOFError, KeyboardInterrupt):
            print("")
            return 0
        action, payload = decide_confirm(ans, len(records))
        if action == "quit":
            print("已退出。")
            return 0
        if action == "start":
            break
        if action == "reselect":
            newpicked = interactive_pick(records)
            if newpicked is None:
                print("已退出。")
                return 0
            picked = newpicked
            continue
        if action == "replan":
            picked = payload
            print("✅ 已改成这个顺序，重新排一遍计划：")
            continue
        # retry：看不懂就重问，绝不默认开跑
        print("看不懂这个输入。直接回车＝开刷 / 输序号如 8,4＝重排 / n＝重选 / q＝退出")

    # ---- 执行 ----
    relogin = make_relogin(auth, cfg)
    results = []
    started = time.time()

    for order, r in enumerate(plan, 1):
        idx, course = r["idx"], r["course"]
        remain = r["remain"] or 0
        if remain <= 0 and r["ok"]:
            print("\n⏭️  [%d/%d] %s 已刷完，跳过" % (order, len(plan), course.course_name))
            results.append({"course": course, "ok": True, "stats": {}, "reason": "",
                            "elapsed": 0.0, "skipped_course": True})
            continue
        print("\n%s" % ("=" * 72))
        print("▶️  [%d/%d] 开始：%s（约 %s）" % (order, len(plan), course.course_name, fmt_duration(remain)))
        print("=" * 72)
        t0 = time.time()
        try:
            r2 = run_course_with_retry(auth, cfg, course, args, relogin, order, len(plan))
        except KeyboardInterrupt:
            print("\n⚠️ 收到中断，正在收尾...")
            results.append({"course": course, "ok": False, "stats": {}, "reason": "用户中断",
                            "elapsed": time.time() - t0})
            break
        except Exception as e:
            logger.error("❌ 课程异常：%s: %s", type(e).__name__, e)
            r2 = {"ok": False, "stats": {}, "reason": "%s: %s" % (type(e).__name__, e),
                  "attempts": 0, "elapsed": time.time() - t0}

        r2.setdefault("elapsed", time.time() - t0)
        r2["course"] = course
        results.append(r2)
        st = r2.get("stats") or {}
        extra = ("（重试 %d 轮）" % r2["attempts"]) if r2.get("attempts", 1) > 1 else ""
        if r2["ok"]:
            print("✅ 完成%s：完成 %s / 跳过 %s / 失败 %s，用时 %s" % (
                extra, st.get("completed_videos", 0), st.get("skipped_videos", 0),
                st.get("failed_videos", 0), fmt_duration(r2["elapsed"])))
        else:
            print("❌ 未完成%s：%s" % (extra, r2["reason"]))

        if order < len(plan) and args.sleep > 0:
            logger.info("休息 %.0f 秒后进入下一门（降低请求密度）...", args.sleep)
            time.sleep(args.sleep)

    # ---- 汇总 ----
    elapsed_all = time.time() - started
    lines = []
    lines.append("=" * 72)
    lines.append("📊 批量刷课汇总")
    lines.append("=" * 72)
    lines.append("%-30s %8s %8s %8s %8s %10s" % ("课程", "完成", "跳过", "失败", "状态", "用时"))
    ok_cnt = fail_cnt = 0
    done_sum = skip_sum = fail_sum = 0
    for r in results:
        st = r.get("stats") or {}
        done = st.get("completed_videos", 0)
        skip = st.get("skipped_videos", 0)
        fail = st.get("failed_videos", 0)
        done_sum += done
        skip_sum += skip
        fail_sum += fail
        status = "✅" if r["ok"] else "❌"
        if r["ok"]:
            ok_cnt += 1
        else:
            fail_cnt += 1
        lines.append("%-30s %8d %8d %8d %8s %10s" % (
            (r["course"].course_name or "")[:30], done, skip, fail, status, fmt_duration(r["elapsed"])))
    lines.append("-" * 72)
    lines.append("合计：%d 门成功 / %d 门失败；本次完成 %d 个视频，跳过 %d，失败 %d；总用时 %s" % (
        ok_cnt, fail_cnt, done_sum, skip_sum, fail_sum, fmt_duration(elapsed_all)))
    lines.append("=" * 72)

    text = "\n".join(lines)
    print("\n" + text)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(SUMMARY_FILE, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print("📄 汇总已保存：%s" % SUMMARY_FILE)
        print("📄 详细日志：%s" % LOG_FILE)
    except Exception as e:
        logger.warning("写汇总文件失败: %s", e)

    return 0 if fail_cnt == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n⚠️ 程序被中断")
        sys.exit(1)
    except Exception as e:
        logger.error("程序异常: %s", e, exc_info=True)
        sys.exit(2)
