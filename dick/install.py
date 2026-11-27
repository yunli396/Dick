import os
import re
import shlex
import shutil
import subprocess
import sys

from .config import LAST_SOURCE, SOURCES
from .models import DickError
from .parsers import NIX_FLAKE_FLAGS

# 原生包管理器的索引过期时，本地记的版本号在镜像上已经不存在——下载会 404（pacman 报
# 「无法从 … 获取文件」/「无法提交处理」，apt 报 Hash Sum mismatch / 404）。这里给出
# 各来源刷新索引的命令，安装失败一次后会自动刷新再重试一次。
REFRESH_COMMANDS = {
    "pacman": ["pacman", "-Sy"],
    "apt": ["apt-get", "update"],
    "apk": ["apk", "update"],
}

STALE_INDEX = re.compile(
    r"无法获取|无法下载|无法从|下载失败|无法提交|Failed to retrieve|Failed to fetch|"
    r"Cannot retrieve|Hash Sum mismatch|校验和不匹配|returned error: 404|404\s+Not Found",
    re.IGNORECASE,
)

# 另一种「本地元数据没跟上」：DICK 自己的索引是刚从网上拉下来的，原生包管理器却不认识这个包。
# 容器与刚装好的系统里很常见——apt 的包列表从没同步过，`apt-get install` 只会说
# 「Unable to locate package」，而 pacman/apk 各有各的说法。刷新一次本地元数据再来一遍就好。
MISSING_LOCALLY = re.compile(
    r"Unable to locate package|Unable to locate|No match for argument|Unable to find a match|"
    r"unable to select packages|no such package|没有匹配|找不到目标|target not found|"
    r"没有找到包|does not provide|is not available",
    re.IGNORECASE,
)

# 玲珑（linyaps）的安装/卸载由系统 D-Bus 上的 PackageManager 服务执行，它用 polkit 的
# org.deepin.linglong.PackageManager1.install|uninstall 规则把关，三条默认值都是 auth_admin。
# 普通用户调用时 polkitd 会去用户桌面会话里找认证代理弹框，网页/手机这种没人守着桌面的
# 场景只会等到「Error 9: not authorized」——所以这里也走 sudo（root 调用不需要 polkit 授权）。
NOT_AUTHORIZED = re.compile(r"not authorized|未授权|权限不足", re.IGNORECASE)

# ll-cli 不允许卸载正在运行的应用，原话是
# 「The application is currently running and cannot be uninstalled. Please turn off the application and try again.」
# 这条只出现在子进程输出里，退出码同样是没有信息量的 255，所以单独认出来补一条中文提示。
RUNNING_APP = re.compile(
    r"currently running|cannot be uninstalled|正在运行|运行中|正在被使用|in use", re.IGNORECASE
)

# AUR 自己没有安装命令：DICK 只准备 `paru -S aur/<包名>` 这样的命令，谁来构建由助手决定。
AUR_HELPERS = ("paru", "yay")
AUR_HELPER_HINT = ("没有找到 AUR 助手（paru 或 yay）；装 AUR 包前先装一个，例如："
                   "sudo pacman -S paru")


def aur_helper():
    """返回本机可用的 AUR 助手名，没有就返回 None。"""
    return next((candidate for candidate in AUR_HELPERS if shutil.which(candidate)), None)


# 「原生」来源 = 直接装进系统的包管理器；flatpak IDE 降级时排到它们之后。
NATIVE_SOURCES = ("pacman", "apt", "dnf", "apk")
FAMILY_NATIVE = {"arch": "pacman", "debian": "apt", "fedora": "dnf", "alpine": "apk"}

# AppStream 分类里代表「IDE / 开发工具」的类别。flatpak 的沙箱碰不到系统级工具链
# （编译器、SDK、容器、shell 环境），IDE 装在 flatpak 里通常会缺这少那，安装时若
# flatpak 排在原生源前面就自动降级（见 Installer._ordered_sources）。
DEVELOPMENT_CATEGORIES = {"IDE", "Development"}


def is_development_tool(package):
    """flatpak 包的 AppStream 分类里有 IDE / Development 就算开发工具。"""
    if package.source != "flatpak" or not package.categories:
        return False
    return bool({category.strip() for category in package.categories.split(",")} & DEVELOPMENT_CATEGORIES)


SANDBOX_HINT = ("flatpak 的 {name} 是 IDE/开发工具：沙箱里访问不到系统级工具链"
                "（编译器、SDK、容器），做开发建议用原生源安装。")


class Installer:
    def __init__(self, settings, index, report, dry_run=False, yes=False, stream=None, password=None):
        self.settings = settings
        self.index = index
        self.report = report
        self.dry_run = dry_run
        self.yes = yes
        self.stream = stream
        # 网页密码框里填的 sudo 密码：只在任务内存里活着，不落盘（由调用方负责用完清掉）。
        self.password = password.rstrip("\r\n") if password else None
        self.auth_failed = False
        self._sudo_ready = None
        # 上一次执行的输出（Web 任务能全量拿到；CLI 至少能拿到 stderr），
        # 用来判断失败是不是「本地索引过期」这种可以自动补救的情况。
        self.last_output = []

    def privileged(self, command):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return command
        if self.dry_run or shutil.which("sudo"):
            return ["sudo", *command]
        raise DickError("系统安装需要 root 或 sudo")

    def sudo_ready(self):
        """sudo 能否在无人值守的情况下直接提权（即已配置 NOPASSWD 或已缓存凭据）。

        Web 任务没有终端，sudo 会直接报「需要密码」并退出——先问一次，失败就给出人话提示，
        而不是让用户对着一句「退出码 1」猜原因。结果缓存在实例上，避免每个包都问一遍。
        """
        if self._sudo_ready is None:
            try:
                self._sudo_ready = subprocess.run(["sudo", "-n", "true"], check=False,
                                                  stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL).returncode == 0
            except OSError:
                self._sudo_ready = False
        return self._sudo_ready

    def sudo_command(self, command):
        """有密码时把 sudo 换成从标准输入读密码的形式；密码本身永远不进命令行。"""
        if self.password and command and command[0] == "sudo":
            return ["sudo", "-S", "-p", "", *command[1:]]
        return command

    @staticmethod
    def looks_like_auth_failure(text):
        return bool(re.search(r"incorrect password|Sorry, try again|Authentication failure|"
                              r"密码不正确|密码尝试错误|认证失败|对不起", text, re.IGNORECASE))

    def looks_like_stale_index(self):
        return bool(self.last_output) and bool(STALE_INDEX.search("\n".join(self.last_output)))

    def looks_like_missing_locally(self):
        return bool(self.last_output) and bool(MISSING_LOCALLY.search("\n".join(self.last_output)))

    def looks_like_not_authorized(self):
        return bool(self.last_output) and bool(NOT_AUTHORIZED.search("\n".join(self.last_output)))

    def looks_like_running_app(self):
        return bool(self.last_output) and bool(RUNNING_APP.search("\n".join(self.last_output)))

    def failure_reason(self, code):
        """失败报告里的一句话：优先用原生命令自己吐的最后一行，其次才轮到退出码。

        只报「退出码 255」等于没说：ll-cli 这类工具的原因全在输出里（正在运行、
        polkit 拒绝、包不存在…），而输出早就被 _stream_run / execute 收进了 last_output。
        """
        for line in reversed(self.last_output or []):
            text = line.strip()
            # 跳过 DICK 自己回显的命令行；它们在演练/执行日志里有，当原因毫无信息量。
            if text and not text.startswith(("执行：", "计划：", "演练：")):
                return text
        return f"退出码 {code}"

    def report_uninstall_hint(self, package):
        """卸载失败后补一条能照做的提示；没有已知模式就不多说。

        只在玲珑上说话：`in use` 这类词在 apt/dnf 的输出里另有含义，
        换成「玲珑不会卸载运行中的应用」就答非所问了。
        """
        if package.source != "linyaps" or not self.looks_like_running_app():
            return False
        self.report(f"{package.source}/{package.name} 正在运行，玲珑不会卸载正在运行的应用"
                    f"（ll-cli ps 可以看到运行中的玲珑应用）。")
        self.report(f"先在应用里退出，或者在宿主终端执行 ll-cli kill {package.name}，然后重试卸载。")
        return True

    def refresh_command(self, source):
        """该来源刷新索引的命令；没有（比如 dnf 会自己更新元数据）就返回 None。"""
        command = REFRESH_COMMANDS.get(source)
        if not command or not self.settings.available(source):
            return None
        return self.privileged(command)

    def _stream_run(self, command):
        """非交互场景（Web 任务）：把子进程的 stdout/stderr 实时回灌到任务日志。"""
        authenticated = bool(self.password) and command[0] == "sudo"
        # 没有密码、也没有终端时才替 sudo 做主：CLI 的 --json 仍有 tty，sudo 自己会弹密码提示。
        if command[0] == "sudo" and not authenticated and not sys.stdin.isatty() and not self.sudo_ready():
            binary = shutil.which(command[1]) or command[1]
            # /usr/sbin 在多数发行版里是 /usr/bin 的软链，sudo 的匹配规则跟实际解析结果有关，
            # 两个路径都给出来最省事。
            paths = ", ".join(dict.fromkeys([binary, os.path.realpath(binary)]))
            self.report("sudo 需要输入密码，而当前任务没有终端，无法提权。")
            self.report("解决办法（三选一）：")
            self.report("  1) 在网页的安装/卸载确认框里填上 sudo 密码（只在任务内存里用一次，不保存）")
            self.report(f"  2) 在宿主终端里给 {command[1]} 配置免密（之后网页里的安装就能直接用）："
                        f"echo \"$USER ALL=(root) NOPASSWD: {paths}\" | "
                        "sudo tee /etc/sudoers.d/dick >/dev/null && sudo chmod 440 /etc/sudoers.d/dick")
            self.report("  3) 在宿主终端里自己执行同一条命令：" + shlex.join(command))
            self.last_output = []
            return 1
        try:
            process = subprocess.Popen(self.sudo_command(command),
                                       stdin=subprocess.PIPE if authenticated else None,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        except OSError as error:
            raise DickError(f"无法执行 {command[0]}：{error}") from error
        if authenticated:
            try:
                process.stdin.write((self.password + "\n").encode("utf-8"))
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass
        pending, seen = "", []
        with process.stdout:
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                pending += chunk.decode("utf-8", "replace")
                while True:
                    breaks = [index for index in (pending.find("\n"), pending.find("\r")) if index >= 0]
                    if not breaks:
                        break
                    index = min(breaks)
                    line, pending = pending[:index].strip(), pending[index + 1:]
                    if line:
                        self.report(line)
                        seen.append(line)
        if pending.strip():
            self.report(pending.strip())
            seen.append(pending.strip())
        code = process.wait()
        self.last_output = seen
        if authenticated and self.looks_like_auth_failure("\n".join(seen)):
            self.auth_failed = True
            self.report("sudo 密码不正确：网页密码框里填的密码没通过验证，请重新输入（没有保存过它）。")
        return code

    def execute(self, command):
        self.report(("计划：" if self.dry_run else "执行：") + shlex.join(command))
        if self.dry_run:
            return 0
        if self.settings.root.resolve() != self.settings.root.__class__("/").resolve():
            raise DickError("--root 只用于读取源配置；系统变更请在真实根目录下执行")
        if callable(self.stream):  # Web 任务：无终端，输出回灌到任务日志
            return self._stream_run(command)
        try:
            if self.stream is None:
                # CLI 直连终端：stdout 照旧继承（颜色与进度条不变，sudo 还是从 /dev/tty 读密码），
                # stderr 收下来既能原样转出，也能用来识别「索引过期」这类可以自动重试的失败。
                completed = subprocess.run(command, check=False, stderr=subprocess.PIPE)
                raw = completed.stderr or b""
                text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
                if text:
                    sys.stderr.write(text)
                    sys.stderr.flush()
                self.last_output = text.splitlines()
                return completed.returncode
            # --json 等带文件 sink 的场景：stderr 跟着 stdout 走，别弄脏 stdout。
            self.last_output = []
            return subprocess.run(command, check=False, stdout=self.stream,
                                  stderr=subprocess.STDOUT).returncode
        except OSError as error:
            raise DickError(f"无法执行 {command[0]}：{error}") from error

    def install_command(self, package):
        source, name = package.source, package.name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.:@-]*", name):
            raise DickError(f"索引中的包名无效：{name!r}")
        confirmation = ["--noconfirm"] if self.yes else []
        if source == "pacman":
            target = f"{package.repository}/{name}" if package.repository else name
            return self.privileged(["pacman", "-S", *confirmation, "--", target])
        if source == "aur":
            if hasattr(os, "geteuid") and os.geteuid() == 0 and not self.dry_run:
                raise DickError("AUR 构建必须以普通用户运行")
            helper = aur_helper()
            if helper is None:
                raise DickError(AUR_HELPER_HINT)
            return [helper, "-S", *confirmation, "--", f"aur/{name}"]
        if source == "flatpak":
            return ["flatpak", "install", *(["-y"] if self.yes else []), "--", package.repository, name]
        if source == "snap":
            return self.privileged(["snap", "install", "--", name])
        if source == "linyaps":
            # 玲珑的服务要 polkit 授权（auth_admin），普通用户调用得靠桌面会话里的认证框；
            # 走 sudo 后由 root 调用，不需要 polkit，也复用网页里的提权密码框。
            return self.privileged(["ll-cli", "install", *(["-y"] if self.yes else []), name])
        if source == "apt":
            return self.privileged(["apt-get", "install", *(["-y"] if self.yes else []), "--", name])
        if source == "dnf":
            return self.privileged(["dnf", "install", *(["-y"] if self.yes else []), "--", name])
        if source == "apk":
            # apk 默认就是非交互的（要它提问才加 -i），--no-cache 保证每次都取最新索引。
            return self.privileged(["apk", "add", "--no-cache", name])
        if source == "guix":
            # guix 装进用户自己的 profile，不需要 root。
            return ["guix", "install", name]
        if source == "nixpkgs":
            return ["nix", *NIX_FLAKE_FLAGS, "profile", "install", f"nixpkgs#{name}"]
        raise DickError(f"不支持安装来源：{source}")

    def _ordered_sources(self, target, sources):
        """安装尝试顺序；若 flatpak 的候选是 IDE/开发工具且前面还有原生源，自动降级。

        flatpak 的沙箱访问不到系统级工具链，IDE 装进去往往缺编译器/SDK/容器。用户把
        flatpak 排在原生源之前时，这里先把 flatpak 挪到最后一个原生源之后再试（snap
        恒在最后，不受影响）。预扫描只在「flatpak 在序、可用、且原生源也参与」时才做，
        免得默认顺序（pacman 在前）下白跑一次 flatpak 搜索。设置里关掉自动来源排序
        （install.autorank = false，见 dick source autorank）后，这里一步都不动。
        """
        order = [source for source in self.settings.priority if source in sources]
        order.extend(source for source in sources if source not in order)
        if not getattr(self.settings, "autorank", True):
            return order, None  # 用户关掉了自动来源排序：完全按配置顺序来
        if "flatpak" not in order or not self.settings.available("flatpak"):
            return order, None
        flatpak_at = order.index("flatpak")
        natives = [source for source in order if source in NATIVE_SOURCES]
        if not natives or order.index(natives[-1]) < flatpak_at:
            return order, None  # 原生源本来就在 flatpak 前面（或没有原生源），无需降级
        try:
            packages, _failures = self.index.search(target, ["flatpak"], exact=True)
        except DickError:
            return order, None  # 索引出了问题就按原顺序装，别把安装堵死
        if len({package.name for package in packages}) != 1 or not is_development_tool(packages[0]):
            return order, None
        self.report(f"{target} 在 flatpak 里是 IDE/开发工具（{packages[0].name}），"
                    "沙箱里访问不到系统级工具链（编译器、SDK、容器），"
                    "已把 flatpak 排到原生源之后尝试。")
        order.remove("flatpak")
        # 插到最后一个原生源之后；snap 恒在末尾（config 层已保证），这里的插入不会越过它。
        order.insert(max(order.index(source) for source in natives if source in order) + 1, "flatpak")
        return order, packages[0]

    def install(self, target, sources):
        attempts = []
        refreshed = set()
        source_order, flatpak_ide = self._ordered_sources(target, sources)
        for source in source_order:
            if not self.settings.available(source):
                attempts.append({"source": source, "error": "原生管理器不可用"})
                continue
            packages, failures = self.index.search(target, [source], exact=True)
            if not packages:
                attempts.append({"source": source, "error": "；".join(failures) or "未找到同名包"})
                continue
            try:
                if len({package.name for package in packages}) > 1:
                    raise DickError("名称匹配多个应用，请使用完整 ID：" + ", ".join(sorted({package.name for package in packages})))
                if source == "flatpak" and is_development_tool(packages[0]):
                    # 预扫描已经报过降级原因的（flatpak_ide 是同一个包）就不重复；
                    # 默认顺序走到这里说明原生源已经失败过了，再提醒一次沙箱的局限。
                    if not flatpak_ide:
                        self.report(SANDBOX_HINT.format(name=packages[0].name))
                command = self.install_command(packages[0])
                code = self.execute(command)
                stale = self.looks_like_stale_index()
                missing = self.looks_like_missing_locally()
                attempts.append({"source": source, "command": command, "returncode": code})
                if code != 0 and (stale or missing) and source not in refreshed:
                    # 两种「本地元数据没跟上」都先刷新一次再重试同一个命令：
                    # 一是索引过期（镜像上换了新版本，本地记的旧文件名一律 404）；
                    # 二是原生包列表从没同步过——DICK 的索引是刚下载的，搜索看得到包，
                    # apt-get 却只会说「Unable to locate package」。
                    refresh = self.refresh_command(source)
                    if refresh:
                        refreshed.add(source)
                        if stale:
                            self.report(f"{source} 的本地索引可能已过期（镜像上找不到这个版本），"
                                        "先刷新索引再重试一次。")
                        else:
                            self.report(f"{source} 本地的包列表里还没有这个包，"
                                        "先同步一次本地元数据再重试。")
                        refresh_code = self.execute(refresh)
                        if refresh_code == 0:
                            code = self.execute(command)
                            stale = self.looks_like_stale_index()
                            missing = self.looks_like_missing_locally()
                            attempts.append({"source": source, "command": command,
                                             "returncode": code, "refreshed": True})
                        else:
                            attempts.append({"source": source, "refresh_command": refresh,
                                             "refresh_returncode": refresh_code})
                            self.report(f"{source} 索引刷新失败（退出码 {refresh_code}）。")
                if code == 0:
                    return {"name": target, "source": source, "dry_run": self.dry_run,
                            "attempts": attempts, "success": True}
                if code < 0 or code in {130, 143}:
                    raise KeyboardInterrupt
                if self.auth_failed:  # 密码不对，换来源也一样过不去
                    self.report("sudo 密码不正确，不再尝试其它来源。")
                    break
                if stale:
                    self.report("本地索引里记的版本在镜像上已经不存在了："
                                "在「更新与升级」里做一次完整升级后再装会更稳。")
                elif missing:
                    self.report(f"{source} 认不出这个包：它可能不在已启用的仓库（组件）里，"
                                "也可能本地包列表还没同步。")
                if source == "linyaps" and self.looks_like_not_authorized():
                    self.report("玲珑的服务要求管理员认证（polkit），这次调用没通过授权。"
                                "可以在宿主终端里先执行一次："
                                f"sudo ll-cli install -y {target}")
                    self.report("或者按 README「权限」一节写一条 polkit 规则"
                                "（/etc/polkit-1/rules.d/49-dick-linglong.rules），"
                                "允许 wheel 组直接安装，之后网页里就不用再授权。")
                self.report(f"{source} 安装失败（退出码 {code}），尝试下一来源")
            except DickError as error:
                attempts.append({"source": source, "error": str(error)})
                self.report(f"{source}：{error}，尝试下一来源")
        return {"name": target, "attempts": attempts, "success": False}

    def uninstall_command(self, package, deep=False):
        source, name = package.source, package.name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.:@-]*", name):
            raise DickError(f"包名无效：{name!r}")
        if source in {"pacman", "aur"}:
            flag = "-Rns" if deep else "-R"
            return self.privileged(["pacman", flag, *(["--noconfirm"] if self.yes else []), "--", name])
        if source == "apt":
            command = ["apt-get", "purge" if deep else "remove", *(["-y"] if self.yes else [])]
            if deep:
                command.append("--autoremove")
            return self.privileged([*command, "--", name])
        if source == "dnf":
            command = ["dnf", "remove", *(["-y"] if self.yes else [])]
            if deep:
                command.append("--setopt=clean_requirements_on_remove=True")
            return self.privileged([*command, "--", name])
        if source == "flatpak":
            return ["flatpak", "uninstall", *(["-y"] if self.yes else []),
                    *(["--delete-data"] if deep else []), name]
        if source == "snap":
            return self.privileged(["snap", "remove", name])
        if source == "linyaps":
            # 同安装：卸载也由 PackageManager 服务执行，用 polkit 的 uninstall 规则（auth_admin）。
            return self.privileged(["ll-cli", "uninstall", name])
        if source == "apk":
            # apk 没有 purge 概念：del 就是删包，是否连带清理依赖由 apk 自己决定。
            return self.privileged(["apk", "del", name])
        if source == "guix":
            return ["guix", "remove", name]
        if source == "nixpkgs":
            return ["nix", *NIX_FLAKE_FLAGS, "profile", "remove", name]
        raise DickError(f"不支持卸载来源：{source}")

    def native_source(self, sources=None):
        preferred = FAMILY_NATIVE.get(self.settings.family)
        ordered = list(dict.fromkeys([preferred, *self.settings.priority]))
        for source in ordered:
            if source in NATIVE_SOURCES and (sources is None or source in sources) and self.settings.available(source):
                return source
        raise DickError("未找到可用的系统包管理器（pacman/apt/dnf/apk）")

    def upgrade_command_for(self, source):
        """生成单个来源的升级命令。"""
        if source == "pacman":
            return self.privileged(["pacman", "-Syu", *(["--noconfirm"] if self.yes else [])])
        if source == "aur":
            if hasattr(os, "geteuid") and os.geteuid() == 0 and not self.dry_run:
                raise DickError("AUR 构建必须以普通用户运行")
            helper = aur_helper()
            if helper is None:
                raise DickError(AUR_HELPER_HINT)
            return [helper, "-Sua", *(["--noconfirm"] if self.yes else [])]
        if source == "apt":
            return self.privileged(["apt-get", "upgrade", *(["-y"] if self.yes else [])])
        if source == "dnf":
            return self.privileged(["dnf", "upgrade", *(["-y"] if self.yes else [])])
        if source == "apk":
            # -U 先更新索引再升级，等价于 apk update && apk upgrade。
            return self.privileged(["apk", "-U", "upgrade"])
        if source == "flatpak":
            return ["flatpak", "update", *(["-y"] if self.yes else [])]
        if source == "snap":
            return self.privileged(["snap", "refresh"])
        if source == "linyaps":
            # 同安装/卸载：走 sudo 绕过 polkit 的 auth_admin 授权；ll-cli upgrade 不接受 -y。
            return self.privileged(["ll-cli", "upgrade"])
        if source == "guix":
            return ["guix", "upgrade"]
        if source == "nixpkgs":
            return ["nix", *NIX_FLAKE_FLAGS, "profile", "upgrade", "--all"]
        raise DickError(f"不支持升级来源：{source}")

    def upgrade_sources(self, sources=None):
        """解析要升级的来源列表；未显式指定时涵盖本系统原生源与所有已启用且可用的跨发行版来源。"""
        if sources is not None:
            requested = list(dict.fromkeys(sources))
            if not requested:
                raise DickError("未指定要升级的来源")
            unavailable = [source for source in requested if not self.settings.available(source)]
            if unavailable:
                raise DickError("以下来源的原生管理器不可用：" + "、".join(unavailable))
            return requested

        preferred = FAMILY_NATIVE.get(self.settings.family)
        native = next(
            (source for source in dict.fromkeys([preferred, *self.settings.priority])
             if source in NATIVE_SOURCES and self.settings.enabled(source) and self.settings.available(source)),
            None,
        )
        non_native = [source for source in self.settings.priority if source not in NATIVE_SOURCES]
        extras = [source for source in SOURCES if source not in NATIVE_SOURCES and source not in non_native]
        if LAST_SOURCE in non_native:
            at = non_native.index(LAST_SOURCE)
            non_native = [*non_native[:at], *extras, *non_native[at:]]
        else:
            non_native = [*non_native, *extras]

        selected = [native] if native else []
        for source in non_native:
            if not (self.settings.enabled(source) and self.settings.available(source)):
                continue
            if source == "aur":
                if aur_helper() is None:
                    continue
                if hasattr(os, "geteuid") and os.geteuid() == 0 and not self.dry_run:
                    self.report("跳过 aur：AUR 构建必须以普通用户运行")
                    continue
            selected.append(source)
        if not selected:
            raise DickError("未找到可用的升级来源；使用 dick source scan 检查已启用的来源")
        return selected

    def upgrade_plan(self, sources=None):
        """生成 [(source, command), ...] 升级计划。"""
        return [(source, self.upgrade_command_for(source)) for source in self.upgrade_sources(sources)]

    def upgrade_command(self, sources=None):
        if isinstance(sources, str):
            return self.upgrade_command_for(sources)
        return self.upgrade_plan(sources)[0][1]

    def upgrade(self, sources=None, plan=None):
        """按计划依次升级各来源；单个来源失败继续后续来源，密码错误或中断则中止。"""
        plan = self.upgrade_plan(sources) if plan is None else plan
        results = []
        for source, command in plan:
            code = self.execute(command)
            if code < 0 or code in {130, 143}:
                raise KeyboardInterrupt
            record = {"source": source, "command": command, "returncode": code,
                      "success": code == 0, "dry_run": self.dry_run}
            if code != 0:
                record["error"] = self.failure_reason(code)
            results.append(record)
            if self.auth_failed:
                self.report("sudo 密码不正确，不再继续升级其它来源。")
                break
            if code != 0:
                self.report(f"{source} 升级失败：{record['error']}")
        return results
