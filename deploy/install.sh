#!/usr/bin/env bash
#
# Bahamut-Auto-Bump systemd system service 自動部署與環境檢測腳本
#
# 安全設計（參考 TW527E/Wherry）：
# - 每個命令都支援 --dry-run（只印出計畫，不改動系統）。
# - 程式碼、.venv 與部署紀錄皆由 root 擁有；特權檔案操作拒絕 symlink。
# - 只同步明確列出的應用程式檔案，絕不對目標目錄做任意 --delete，也不覆寫既有設定與資料。
# - 只讀取 config.toml 的非秘密欄位；密碼、TOTP、Bot Token、代理帳密、授權金鑰一律不印出。
# - uninstall --purge-data 必須核對 root 擁有的部署紀錄並確認服務已停止。
#
#   bash deploy/install.sh check       # 唯讀環境檢測（不需 root）
#   sudo deploy/install.sh install     # 首次安裝（預設命令）
#   sudo deploy/install.sh update      # 先檢查與備份，再更新程式、套件與 unit 並重啟
#   bash deploy/install.sh status      # 安全顯示服務狀態（不印程序參數與原始日誌）
#   sudo deploy/install.sh uninstall   # 移除服務（預設保留設定與資料）

set -Eeuo pipefail

PROG="$(basename "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"

# ── 預設值（可用選項覆寫）────────────────────────────────────────────────────
SOURCE_DIR="$REPO_ROOT"
PREFIX="/opt/Bahamut-Auto-Bump"
CONFIG_FILE=""
SERVICE_NAME="bahamut-auto-bump"
SERVICE_USER="bahamut-bump"
SERVICE_GROUP=""
BACKUP_DIR="/var/backups/bahamut-auto-bump"
MARKER_DIR="/etc/bahamut-auto-bump"
PYTHON_BIN=""
XVFB_BIN=""
XVFB_SCREEN="1920x1080x24"
DRY_RUN=0
ASSUME_YES=0
DO_START=1
DO_GIT_PULL=0
SKIP_SYSDEPS=0
UPGRADE_DEPS=1
PURGE_DATA=0
GROUP_GIVEN=0
COMMAND=""
SERVICE_STOPPED_BY_UPDATE=0

# 明確同步的應用程式檔案清單（絕不刪除目標目錄中的使用者自訂設定／設定檔）
APP_FILES=(
  bahamut_auto_bump.py
  diagnose_access.py
  export_bahamut_session.py
  requirements.txt
  config.example.toml
  bahamut-auto-bump.service
  README.md
  deploy/install.sh
  deploy/README.md
)

# 從 config.toml 讀出的非秘密設定
CFG_ENGINE="chrome"
CFG_HEADLESS="true"
CFG_GEOIP="false"
CFG_USER_DATA_DIR=""
CFG_PROXY_SCHEME=""
CFG_STATE_FILE="state.json"
CFG_TELEGRAM_STATE_FILE="telegram_state.json"
CFG_STORAGE_STATE=""

# ── 輸出工具 ─────────────────────────────────────────────────────────────────
log()  { printf '\033[1;34m▸\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m✔\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m✘\033[0m %s\n' "$*" >&2; trap - ERR; exit 1; }

on_error() {
  local code=$?
  printf '\033[1;31m✘\033[0m 第 %s 行執行失敗（結束碼 %s）；系統可能停在中途狀態，請看上面的訊息再重跑。\n' \
    "${BASH_LINENO[0]:-?}" "$code" >&2
  if (( SERVICE_STOPPED_BY_UPDATE )) && (( ! DRY_RUN )); then
    warn "嘗試重新啟動先前運作中的服務：${SERVICE_NAME}.service"
    systemctl start "${SERVICE_NAME}.service" 2>/dev/null || warn "無法自動重新啟動 ${SERVICE_NAME}.service，請手動檢查。"
  fi
}
trap on_error ERR

TMP_PATHS=()
cleanup() { local p; for p in ${TMP_PATHS[@]+"${TMP_PATHS[@]}"}; do rm -rf -- "$p"; done; }
trap cleanup EXIT

quote_cmd() { local out="" a; for a in "$@"; do out+="$(printf '%q ' "$a")"; done; printf '%s' "${out% }"; }
dry_note()  { printf '  \033[2m[dry-run]\033[0m %s\n' "$*"; }

run() {
  if (( DRY_RUN )); then dry_note "$(quote_cmd "$@")"; return 0; fi
  printf '  \033[2m$ %s\033[0m\n' "$(quote_cmd "$@")"
  "$@"
}

run_as_user_read_only() {
  if [[ "$(id -un)" == "$SERVICE_USER" ]]; then
    "$@"
  elif command -v runuser >/dev/null 2>&1; then
    runuser -u "$SERVICE_USER" -- env HOME="$PREFIX" "$@"
  else
    sudo -u "$SERVICE_USER" -H "$@"
  fi
}

need_root() {
  (( DRY_RUN )) && return 0
  [[ ${EUID:-$(id -u)} -eq 0 ]] || die "需要 root 權限。請用：sudo $PROG $COMMAND"
}

need_linux() {
  if [[ "$(uname -s)" != "Linux" ]]; then
    if (( DRY_RUN )); then warn "目前不是 Linux（$(uname -s)）；--dry-run 只印出計畫，不會真的部署。"; return 0; fi
    die "這個腳本只能在 Linux 上部署 systemd service（目前是 $(uname -s)）。"
  fi
  if [[ "$COMMAND" != "check" ]] && ! command -v systemctl >/dev/null 2>&1; then
    (( DRY_RUN )) && { warn "找不到 systemctl；--dry-run 繼續輸出計畫。"; return 0; }
    die "找不到 systemctl；這台主機不是 systemd 系統。"
  fi
}

reject_symlink() {
  local path="$1"
  [[ ! -L "$path" ]] || die "基於安全原則拒絕操作符號連結：$path"
}

usage() {
  cat <<EOF
$PROG — Bahamut-Auto-Bump 的自動部署、環境檢測與更新腳本

用法：
  bash $PROG check [選項]
  sudo $PROG <install|update|uninstall> [選項]
  bash $PROG status [選項]

命令：
  check        唯讀環境檢測（OS/架構/Python/套件版本/Xvfb/Windows 字型/授權金鑰）
  install      首次安裝（預設）：檢查並安裝系統依賴、建帳號與 .venv、驗證並安裝 unit、啟用並啟動
  update       自動更新：先檢查依賴與設定、停止服務並備份、同步程式、更新 .venv 與 unit 後重啟
  status       安全顯示 systemd 狀態欄位（不輸出程序命令列與原始日誌，避免外洩代理參數）
  uninstall    停止並移除 unit（預設保留設定與資料；--purge-data 需吻合 root 部署紀錄）

選項：
  --source DIR         程式碼來源目錄（預設：$REPO_ROOT）
  --prefix DIR         程式與資料安裝位置（預設：$PREFIX）
  --config FILE        config.toml 路徑（預設：<prefix>/config.toml；check 時優先 <source>/config.toml）
  --service NAME       systemd unit 名稱（預設：$SERVICE_NAME）
  --user NAME          服務執行帳號（預設：$SERVICE_USER）
  --group NAME         服務執行群組（預設：與帳號同名）
  --backup-dir DIR     update 的備份目錄（預設：$BACKUP_DIR）
  --xvfb-screen SPEC   Xvfb 虛擬螢幕解析度（預設：$XVFB_SCREEN）
  --git-pull           update 前先於 --source 執行 git pull --ff-only
  --skip-sysdeps       跳過 apt/dnf/pacman 系統套件安裝
  --no-upgrade-deps    update 時不升級 pip 套件（僅確認已安裝）
  --no-start           安裝或更新後不要自動啟動服務
  --purge-data         uninstall 時一併刪除 --prefix（需符合部署紀錄且需 --yes 或互動確認）
  --dry-run            只印出即將執行的動作，不改動系統
  -y, --yes            跳過互動確認
  -h, --help           顯示說明
EOF
}

parse_args() {
  if (( $# > 0 )); then
    case "$1" in
      check|doctor|install|update|status|uninstall)
        COMMAND="$1"
        [[ "$COMMAND" == "doctor" ]] && COMMAND="check"
        shift
        ;;
      -h|--help)
        usage; exit 0
        ;;
      --*)
        COMMAND="install"
        ;;
      *)
        die "未知命令：$1（請執行 $PROG --help）"
        ;;
    esac
  else
    COMMAND="install"
  fi

  while (( $# > 0 )); do
    case "$1" in
      --source)          SOURCE_DIR="${2:?--source 需要參數}"; shift 2 ;;
      --prefix)          PREFIX="${2:?--prefix 需要參數}"; shift 2 ;;
      --config)          CONFIG_FILE="${2:?--config 需要參數}"; shift 2 ;;
      --service)         SERVICE_NAME="${2:?--service 需要參數}"; shift 2 ;;
      --user)            SERVICE_USER="${2:?--user 需要參數}"; shift 2 ;;
      --group)           SERVICE_GROUP="${2:?--group 需要參數}"; GROUP_GIVEN=1; shift 2 ;;
      --backup-dir)      BACKUP_DIR="${2:?--backup-dir 需要參數}"; shift 2 ;;
      --xvfb-screen)     XVFB_SCREEN="${2:?--xvfb-screen 需要參數}"; shift 2 ;;
      --git-pull)        DO_GIT_PULL=1; shift ;;
      --skip-sysdeps)    SKIP_SYSDEPS=1; shift ;;
      --no-upgrade-deps) UPGRADE_DEPS=0; shift ;;
      --no-start)        DO_START=0; shift ;;
      --purge-data)      PURGE_DATA=1; shift ;;
      --dry-run)         DRY_RUN=1; shift ;;
      -y|--yes)          ASSUME_YES=1; shift ;;
      -h|--help)         usage; exit 0 ;;
      *)                 die "未知選項：$1（請執行 $PROG --help）" ;;
    esac
  done

  [[ -n "$SERVICE_GROUP" ]] || SERVICE_GROUP="$SERVICE_USER"
  if [[ -z "$CONFIG_FILE" ]]; then
    if [[ "$COMMAND" == "check" && -f "$SOURCE_DIR/config.toml" ]]; then
      CONFIG_FILE="$SOURCE_DIR/config.toml"
    else
      CONFIG_FILE="$PREFIX/config.toml"
    fi
  elif [[ "$CONFIG_FILE" != /* ]]; then
    CONFIG_FILE="$(cd -- "$(dirname -- "$CONFIG_FILE")" && pwd -P)/$(basename -- "$CONFIG_FILE")"
  fi
}

validate_paths() {
  local name value
  for name in SOURCE_DIR PREFIX CONFIG_FILE BACKUP_DIR; do
    value="${!name}"
    [[ "$value" == /* ]] || die "$name 必須是絕對路徑（目前：$value）"
    # 嚴格限制路徑字元，防止 systemd 的 % / $ 展開或命令列注入
    [[ "$value" =~ ^[A-Za-z0-9_./@-]+$ ]] || die "$name 包含不允許字元（僅允許英數字與 / . _ - @，禁止空白、\$、%、引號等）：$value"
    # 拒絕 .. 路徑穿越段，避免 /opt/../etc 繞過保護目錄檢查
    [[ ! "$value" =~ (^|/)\.\.(/|$) ]] || die "$name 不能包含 .. 路徑穿越段（目前：$value）"
  done
  if command -v realpath >/dev/null 2>&1; then
    PREFIX="$(realpath -m -- "$PREFIX")"
    CONFIG_FILE="$(realpath -m -- "$CONFIG_FILE")"
  fi
  [[ "$SERVICE_NAME" =~ ^[A-Za-z0-9_.@-]+$ ]] || die "--service 只允許英數字與 _ . @ -（目前：$SERVICE_NAME）"
  [[ "$SERVICE_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "--user 不是合法的 Linux 帳號名稱（目前：$SERVICE_USER）"
  [[ "$SERVICE_GROUP" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "--group 不是合法的 Linux 群組名稱（目前：$SERVICE_GROUP）"
  [[ "$XVFB_SCREEN" =~ ^[0-9]+x[0-9]+x(16|24|32)$ ]] || die "--xvfb-screen 格式需如 1920x1080x24（目前：$XVFB_SCREEN）"

  if [[ "$COMMAND" == "install" || "$COMMAND" == "update" ]]; then
    case "$PREFIX" in
      /|/etc|/etc/*|/usr|/usr/*|/bin|/bin/*|/sbin|/sbin/*|/lib|/lib/*|/lib64|/lib64/*|/var|/home|/home/*|/root|/root/*|/run/user|/run/user/*)
        die "不允許使用系統或家目錄路徑作為 --prefix：$PREFIX（ProtectHome=true 亦禁止家目錄；請使用如 /opt/Bahamut-Auto-Bump）" ;;
    esac
  fi
}

# ── 環境偵測工具 ─────────────────────────────────────────────────────────────
is_protected_home_path() {
  case "$1" in
    /home/*|/root|/root/*|/run/user/*) return 0 ;;
    *) return 1 ;;
  esac
}

detect_python() {
  local cand path real_path ver major minor fallback=""
  local -a candidates=(
    /usr/bin/python3 /usr/bin/python3.14 /usr/bin/python3.13 /usr/bin/python3.12 /usr/bin/python3.11
    /usr/local/bin/python3
    python3 python3.14 python3.13 python3.12 python3.11
  )
  for cand in "${candidates[@]}"; do
    if [[ "$cand" == /* ]]; then
      [[ -x "$cand" ]] || continue
      path="$cand"
    else
      path="$(command -v "$cand" 2>/dev/null || true)"
      [[ -n "$path" ]] || continue
    fi
    ver="$("$path" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
    major="${ver%%.*}"
    minor="${ver#*.}"
    if [[ -n "$major" && -n "$minor" ]] && (( major > 3 || (major == 3 && minor >= 11) )); then
      real_path="$(readlink -f "$path" 2>/dev/null || echo "$path")"
      if is_protected_home_path "$path" || is_protected_home_path "$real_path"; then
        [[ -z "$fallback" ]] && fallback="$path"
      else
        PYTHON_BIN="$path"
        return 0
      fi
    fi
  done
  if [[ -n "$fallback" ]]; then
    PYTHON_BIN="$fallback"
    return 0
  fi
  return 1
}

validate_system_python_for_service() {
  detect_python || die "找不到 Python >= 3.11；請先安裝系統 Python 3.11 以上版本。"
  local real_py base_prefix
  real_py="$(readlink -f "$PYTHON_BIN" 2>/dev/null || echo "$PYTHON_BIN")"
  base_prefix="$("$PYTHON_BIN" -c 'import sys; print(sys.base_prefix)' 2>/dev/null || true)"
  if is_protected_home_path "$PYTHON_BIN" || is_protected_home_path "$real_py" || is_protected_home_path "$base_prefix"; then
    die "偵測到的 Python（$PYTHON_BIN -> $real_py）位於家目錄下，在 systemd ProtectHome=true 下無法執行；請安裝系統層級的 /usr/bin/python3 (>=3.11)。"
  fi
  if [[ -x "$PREFIX/.venv/bin/python" ]]; then
    local venv_real venv_base
    venv_real="$(readlink -f "$PREFIX/.venv/bin/python" 2>/dev/null || true)"
    venv_base="$("$PYTHON_BIN" -c 'import pathlib, sys
cfg = pathlib.Path(sys.argv[1])
for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
    if line.strip().startswith("home"):
        print(line.split("=", 1)[1].strip())
        break' "$PREFIX/.venv/pyvenv.cfg" 2>/dev/null || true)"
    if is_protected_home_path "$venv_real" || is_protected_home_path "$venv_base"; then
      die "既有 $PREFIX/.venv 指向家目錄 Python（$venv_real / $venv_base），在 ProtectHome=true 下無法運作；請移除舊 .venv 後重新安裝。"
    fi
  fi
}

detect_pkg_manager() {
  if command -v apt-get >/dev/null 2>&1; then
    printf 'apt'
  elif command -v dnf >/dev/null 2>&1; then
    printf 'dnf'
  elif command -v pacman >/dev/null 2>&1; then
    printf 'pacman'
  else
    printf 'unknown'
  fi
}

# 僅讀取 config.toml 中的非秘密欄位，使用逐行 KEY=VALUE 避免空欄位錯位；解析失敗回傳非零
read_nonsecret_config() {
  local file="$1"
  [[ -r "$file" ]] || return 1
  [[ -n "$PYTHON_BIN" ]] || detect_python || return 1
  local parsed line key val
  if ! parsed="$("$PYTHON_BIN" - "$file" <<'PY'
import sys, tomllib, urllib.parse
from pathlib import Path

data = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
b = data.get("browser")
if b is None:
    b = {}
if not isinstance(b, dict):
    raise ValueError("[browser] must be a table")
engine = str(b.get("engine", "chrome")).strip().lower() or "chrome"
if engine not in {"chrome", "cloakbrowser"}:
    raise ValueError(f"Unsupported [browser] engine: {engine!r}")
headless = b.get("headless", True)
if not isinstance(headless, bool):
    raise ValueError("[browser] headless must be a boolean")
geoip = b.get("geoip", False)
if not isinstance(geoip, bool):
    raise ValueError("[browser] geoip must be a boolean")
udd = str(b.get("user_data_dir", "")).strip()
proxy = str(b.get("proxy", "")).strip()
scheme = ""
if proxy:
    parsed_proxy = urllib.parse.urlsplit(proxy)
    if parsed_proxy.scheme not in {"http", "https", "socks5"} or not parsed_proxy.hostname:
        raise ValueError("Invalid [browser] proxy URL")
    scheme = parsed_proxy.scheme
sched = data.get("schedule") or {}
tg = data.get("telegram") or {}
state_file = str(sched.get("state_file", "state.json")).strip() or "state.json"
tg_state = str(tg.get("state_file", "telegram_state.json")).strip() or "telegram_state.json"
storage_state = str(b.get("storage_state", "")).strip()

for k, v in (
    ("CFG_ENGINE", engine),
    ("CFG_HEADLESS", "true" if headless else "false"),
    ("CFG_GEOIP", "true" if geoip else "false"),
    ("CFG_USER_DATA_DIR", udd),
    ("CFG_PROXY_SCHEME", scheme),
    ("CFG_STATE_FILE", state_file),
    ("CFG_TELEGRAM_STATE_FILE", tg_state),
    ("CFG_STORAGE_STATE", storage_state),
):
    print(f"{k}={v}")
PY
)"; then
    return 1
  fi
  while IFS= read -r line; do
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      CFG_ENGINE)              CFG_ENGINE="$val" ;;
      CFG_HEADLESS)            CFG_HEADLESS="$val" ;;
      CFG_GEOIP)               CFG_GEOIP="$val" ;;
      CFG_USER_DATA_DIR)       CFG_USER_DATA_DIR="$val" ;;
      CFG_PROXY_SCHEME)        CFG_PROXY_SCHEME="$val" ;;
      CFG_STATE_FILE)          CFG_STATE_FILE="$val" ;;
      CFG_TELEGRAM_STATE_FILE) CFG_TELEGRAM_STATE_FILE="$val" ;;
      CFG_STORAGE_STATE)       CFG_STORAGE_STATE="$val" ;;
    esac
  done <<<"$parsed"
}

check_windows_fonts() {
  local required=("Segoe UI" "Calibri" "Consolas" "Courier New")
  local missing=() font
  if ! command -v fc-list >/dev/null 2>&1; then
    echo "fontconfig(fc-list)"
    return 1
  fi
  local installed
  installed="$(fc-list : family 2>/dev/null || true)"
  for font in "${required[@]}"; do
    if ! grep -Fqi "$font" <<<"$installed"; then
      missing+=("$font")
    fi
  done
  if (( ${#missing[@]} > 0 )); then
    printf '%s' "${missing[*]}"
    return 1
  fi
  return 0
}

check_source() {
  local rel
  for rel in "${APP_FILES[@]}"; do
    [[ -f "$SOURCE_DIR/$rel" ]] || die "在 $SOURCE_DIR 找不到必要檔案 $rel；請確認 --source 目錄。"
  done
}

# ── check（唯讀環境自動檢測）────────────────────────────────────────────────
cmd_check() {
  local issues=0 pkgmgr arch venv_py
  arch="$(uname -m)"
  pkgmgr="$(detect_pkg_manager)"
  log "系統環境：$(uname -s) $arch（套件管理員：$pkgmgr）"

  if detect_python; then
    ok "Python：$PYTHON_BIN（$("$PYTHON_BIN" --version 2>&1)）"
    if is_protected_home_path "$PYTHON_BIN"; then
      warn "偵測到的 Python 位於家目錄下，systemd ProtectHome=true 時需改用 /usr/bin/python3。"
    fi
  else
    warn "找不到 Python >= 3.11。"
    issues=$((issues + 1))
  fi

  if [[ -e "$CONFIG_FILE" ]]; then
    if [[ -L "$CONFIG_FILE" ]]; then
      warn "設定檔 $CONFIG_FILE 是符號連結，部署腳本會拒絕操作符號連結。"
      issues=$((issues + 1))
    elif read_nonsecret_config "$CONFIG_FILE"; then
      ok "設定檔：$CONFIG_FILE（engine=$CFG_ENGINE, headless=$CFG_HEADLESS, geoip=$CFG_GEOIP${CFG_PROXY_SCHEME:+, proxy=$CFG_PROXY_SCHEME}）"
      local mode
      mode="$(stat -c '%a' "$CONFIG_FILE" 2>/dev/null || true)"
      if [[ -n "$mode" && "$mode" != "600" && "$mode" != "640" && "$mode" != "400" ]]; then
        warn "config.toml 權限為 $mode，建議設為 600 或 640"
      fi
    else
      warn "無法解析設定檔 $CONFIG_FILE（TOML 語法或欄位型別錯誤）。"
      issues=$((issues + 1))
    fi
  else
    warn "找不到設定檔：$CONFIG_FILE（將使用預設值檢查）"
  fi

  venv_py=""
  if [[ -x "$PREFIX/.venv/bin/python" ]]; then
    venv_py="$PREFIX/.venv/bin/python"
  elif [[ -x "$SOURCE_DIR/.venv/bin/python" ]]; then
    venv_py="$SOURCE_DIR/.venv/bin/python"
  fi
  if [[ -n "$venv_py" ]]; then
    local pkg_cmd=("$venv_py" - "$CFG_ENGINE" "$CFG_GEOIP")
    local pkg_report="" pkg_rc=0
    local probe_code='
import importlib.metadata as md, re, sys
def parse_ver(v):
    nums = [int(x) for x in re.findall(r"\d+", v)[:3]]
    while len(nums) < 3: nums.append(0)
    return tuple(nums)
engine, geoip = sys.argv[1], sys.argv[2] == "true"
checks = [("playwright", (1, 53, 0), (1, 66, 0)), ("cloakbrowser", (0, 7, 3), None)]
if engine == "cloakbrowser" and geoip:
    checks += [("geoip2", (4, 0, 0), None), ("socksio", (1, 0, 0), None)]
out, bad = [], False
for name, lo, hi in checks:
    try:
        v = md.version(name)
        t = parse_ver(v)
        if t < lo or (hi is not None and t >= hi):
            out.append(f"{name}={v}(OUT_OF_RANGE)")
            bad = True
        else:
            out.append(f"{name}={v}")
    except md.PackageNotFoundError:
        out.append(f"{name}=MISSING")
        bad = True
print(" ".join(out))
sys.exit(1 if bad else 0)
'
    # 若以 root 執行 check 且服務帳號存在，降權以服務帳號執行 venv 檢查
    if [[ ${EUID:-$(id -u)} -eq 0 ]] && id -u "$SERVICE_USER" >/dev/null 2>&1; then
      pkg_report="$(run_as_user_read_only "${pkg_cmd[@]}" <<<"$probe_code" 2>&1)" || pkg_rc=$?
    else
      pkg_report="$("${pkg_cmd[@]}" <<<"$probe_code" 2>&1)" || pkg_rc=$?
    fi
    if (( pkg_rc != 0 )); then
      warn "虛擬環境套件檢查未通過（$venv_py）：${pkg_report:-probe failed}"
      issues=$((issues + 1))
    else
      ok "虛擬環境套件（$venv_py）：$pkg_report"
    fi
  else
    warn "找不到 .venv（未在 $PREFIX/.venv 或 $SOURCE_DIR/.venv 建立）"
    issues=$((issues + 1))
  fi

  if [[ "$CFG_ENGINE" == "cloakbrowser" ]]; then
    if [[ -f "$PREFIX/.cloakbrowser/license.key" ]]; then
      ok "CloakBrowser 授權（服務可用）：$PREFIX/.cloakbrowser/license.key"
    elif [[ -n "${CLOAKBROWSER_LICENSE_KEY:-}" ]]; then
      warn "僅目前 shell 設定了 CLOAKBROWSER_LICENSE_KEY（systemd 服務無法讀取；請以服務帳號執行 -m cloakbrowser login 或設於 systemd drop-in）"
    elif [[ -f "${HOME:-}/.cloakbrowser/license.key" ]]; then
      warn "僅目前使用者家目錄有 ${HOME}/.cloakbrowser/license.key（systemd 服務帳號 $SERVICE_USER 無法讀取）"
    else
      warn "未偵測到 CloakBrowser license.key（首次部署請以服務帳號執行：sudo -u $SERVICE_USER -H $PREFIX/.venv/bin/python -m cloakbrowser login）"
    fi

    local missing_fonts=""
    if missing_fonts="$(check_windows_fonts)"; then
      ok "Windows 核心字型：已安裝（適合 Linux 偽裝 Windows 指紋）"
    else
      warn "缺少 Windows 核心字型：$missing_fonts（CloakBrowser 在 Linux 偽裝 Windows 時強烈建議補裝，詳見 deploy/README.md）"
    fi
  else
    if command -v google-chrome-stable >/dev/null 2>&1 || command -v google-chrome >/dev/null 2>&1; then
      ok "系統 Chrome：$(command -v google-chrome-stable || command -v google-chrome)"
    else
      warn "找不到 google-chrome-stable（engine=chrome 需要安裝 Google Chrome Stable）"
      issues=$((issues + 1))
    fi
  fi

  if [[ "$CFG_HEADLESS" == "false" ]]; then
    if command -v xvfb-run >/dev/null 2>&1; then
      ok "Xvfb：$(command -v xvfb-run)（headless=false 無螢幕伺服器可用）"
    elif [[ -n "${DISPLAY:-}" || -n "${WAYLAND_DISPLAY:-}" ]]; then
      ok "圖形顯示：已偵測到本機桌面（DISPLAY=${DISPLAY:-} WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-}）；若部署至無螢幕伺服器請安裝 xvfb"
    else
      warn "headless=false 但找不到 xvfb-run 且無 DISPLAY；請安裝 xvfb"
      issues=$((issues + 1))
    fi
  fi

  if [[ "$CFG_ENGINE" == "cloakbrowser" && "$CFG_USER_DATA_DIR" == *"chrome-profile"* ]]; then
    warn "config.toml 的 user_data_dir 仍指向 $CFG_USER_DATA_DIR，建議改為獨立的 $PREFIX/cloakbrowser-profile"
  fi

  if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files "${SERVICE_NAME}.service" >/dev/null 2>&1; then
    local active
    active="$(systemctl is-active "${SERVICE_NAME}.service" 2>/dev/null || true)"
    ok "systemd 服務 ${SERVICE_NAME}.service：${active:-未啟用}"
  fi

  if (( issues > 0 )); then
    warn "檢測完成：發現 $issues 項必要缺漏，請先補齊或執行 sudo $PROG install。"
    trap - ERR
    exit 1
  fi
  ok "環境檢測通過。"
}

# ── 系統套件安裝 ─────────────────────────────────────────────────────────────
install_sysdeps() {
  (( SKIP_SYSDEPS )) && { ok "已指定 --skip-sysdeps，跳過系統套件安裝。"; return 0; }
  local pkgmgr pkgs=()
  pkgmgr="$(detect_pkg_manager)"
  case "$pkgmgr" in
    apt)
      command -v python3 >/dev/null 2>&1 || pkgs+=(python3)
      pkgs+=(python3-venv fontconfig)
      [[ "$CFG_HEADLESS" == "false" ]] && ! command -v xvfb-run >/dev/null 2>&1 && pkgs+=(xvfb)
      if (( ${#pkgs[@]} > 0 )); then
        log "安裝缺少的系統套件（apt）：${pkgs[*]}"
        run apt-get update
        run apt-get install -y "${pkgs[@]}"
      fi
      ;;
    dnf)
      command -v python3 >/dev/null 2>&1 || pkgs+=(python3)
      pkgs+=(fontconfig)
      [[ "$CFG_HEADLESS" == "false" ]] && ! command -v xvfb-run >/dev/null 2>&1 && pkgs+=(xorg-x11-server-Xvfb)
      if (( ${#pkgs[@]} > 0 )); then
        log "安裝缺少的系統套件（dnf）：${pkgs[*]}"
        run dnf install -y "${pkgs[@]}"
      fi
      ;;
    pacman)
      command -v python3 >/dev/null 2>&1 || pkgs+=(python)
      pkgs+=(fontconfig)
      [[ "$CFG_HEADLESS" == "false" ]] && ! command -v xvfb-run >/dev/null 2>&1 && pkgs+=(xorg-server-xvfb)
      if (( ${#pkgs[@]} > 0 )); then
        log "安裝缺少的系統套件（pacman）：${pkgs[*]}"
        run pacman -S --needed --noconfirm "${pkgs[@]}"
      fi
      ;;
    *)
      warn "未辨識的套件管理員，略過系統套件自動安裝；請自行確認已安裝 python3 (>=3.11)、fontconfig 與 xvfb。"
      ;;
  esac
}

validate_xvfb_ready() {
  if [[ "$CFG_HEADLESS" == "false" ]]; then
    XVFB_BIN="$(command -v xvfb-run 2>/dev/null || true)"
    if [[ -z "$XVFB_BIN" ]]; then
      if (( DRY_RUN )); then
        XVFB_BIN="/usr/bin/xvfb-run"
        warn "[dry-run] 本機未安裝 xvfb-run，預覽先以 $XVFB_BIN 代入；正式部署須先安裝 xvfb。"
      else
        die "config.toml 設為 headless = false，但找不到 xvfb-run；請安裝 xvfb（或移除 --skip-sysdeps）。"
      fi
    fi
  fi
}

# ── 帳號、目錄、明確同步與虛擬環境（root 擁有程式碼與 venv）──────────────────
ensure_account() {
  local nologin="/usr/sbin/nologin"
  [[ -x "$nologin" ]] || nologin="/sbin/nologin"
  [[ -x "$nologin" ]] || nologin="/bin/false"

  if (( GROUP_GIVEN )) && ! getent group "$SERVICE_GROUP" >/dev/null 2>&1; then
    run groupadd --system "$SERVICE_GROUP"
  fi
  if id -u "$SERVICE_USER" >/dev/null 2>&1; then
    ok "服務帳號 $SERVICE_USER 已存在，沿用。"
  else
    run useradd --system --home-dir "$PREFIX" --shell "$nologin" "$SERVICE_USER"
    (( DRY_RUN )) || ok "已建立系統帳號 $SERVICE_USER。"
  fi
}

ensure_dirs() {
  reject_symlink "$PREFIX"
  # 頂層目錄設 root:$SERVICE_GROUP 1775（sticky bit），服務帳號可建立 state.json 等檔案，
  # 但無法刪除或替換 root 擁有的程式碼、.venv 與設定檔。
  run install -d -o root -g "$SERVICE_GROUP" -m 1775 "$PREFIX"
  run install -d -o root -g root -m 0755 "$PREFIX/deploy"
  run install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 "$PREFIX/.cloakbrowser"
  if [[ "$CFG_ENGINE" == "cloakbrowser" ]]; then
    run install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 "$PREFIX/cloakbrowser-profile"
  fi
}

sync_source() {
  if [[ "${SOURCE_DIR%/}" == "${PREFIX%/}" ]]; then
    ok "程式碼來源與安裝目錄相同，跳過同步。"
    return 0
  fi
  log "同步明確列出的應用程式檔案：$SOURCE_DIR → $PREFIX"
  local rel mode dst
  for rel in "${APP_FILES[@]}"; do
    dst="$PREFIX/$rel"
    reject_symlink "$dst"
    mode="0644"
    [[ "$rel" == "deploy/install.sh" || "$rel" == "bahamut_auto_bump.py" || "$rel" == "diagnose_access.py" || "$rel" == "export_bahamut_session.py" ]] && mode="0755"
    run install -o root -g root -m "$mode" "$SOURCE_DIR/$rel" "$dst"
  done
}

ensure_config() {
  reject_symlink "$CONFIG_FILE"
  if [[ -f "$CONFIG_FILE" ]]; then
    ok "保留既有設定檔：$CONFIG_FILE（不覆寫）"
    run chown "root:$SERVICE_GROUP" "$CONFIG_FILE"
    run chmod 0640 "$CONFIG_FILE"
  else
    log "初始化設定檔：$CONFIG_FILE（來自 config.example.toml，root:$SERVICE_GROUP 0640）"
    run install -o root -g "$SERVICE_GROUP" -m 0640 "$PREFIX/config.example.toml" "$CONFIG_FILE"
  fi
}

ensure_venv() {
  local venv_dir="$PREFIX/.venv"
  local need_recreate=0
  reject_symlink "$venv_dir"
  if [[ -d "$venv_dir" ]]; then
    # 安全檢查：若既有 .venv 不是完全由 root 擁有（例如舊版手動安裝交給服務帳號擁有）或
    # 存在群組／其他人可寫權限，絕不以 root 執行其中的 pip，而是直接安全重建。
    if [[ ! -x "$venv_dir/bin/python" || ! -x "$venv_dir/bin/pip" ]]; then
      need_recreate=1
    elif [[ -n "$(find "$venv_dir" -maxdepth 3 \( ! -user 0 -o -perm /022 \) -print -quit 2>/dev/null || true)" ]]; then
      warn "偵測到既有 $venv_dir 含有非 root 擁有或非唯讀的檔案，為避免提權風險將重建為 root 擁有的虛擬環境。"
      need_recreate=1
    else
      local vver vmajor vminor
      vver="$("$venv_dir/bin/python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
      vmajor="${vver%%.*}"
      vminor="${vver#*.}"
      if [[ -z "$vmajor" || -z "$vminor" ]] || ! (( vmajor > 3 || (vmajor == 3 && vminor >= 11) )); then
        warn "既有 $venv_dir 的 Python 版本（${vver:-unknown}）低於 3.11，將以 $PYTHON_BIN 重建。"
        need_recreate=1
      fi
    fi
  else
    need_recreate=1
  fi

  if (( need_recreate )); then
    [[ -d "$venv_dir" ]] && run rm -rf -- "$venv_dir"
    log "建立 root 擁有的虛擬環境：$venv_dir"
    run "$PYTHON_BIN" -m venv "$venv_dir"
  fi
  if (( UPGRADE_DEPS )); then
    log "安裝／升級 Python 依賴（requirements.txt）"
    run "$venv_dir/bin/pip" install --upgrade pip
    run "$venv_dir/bin/pip" install --upgrade -r "$PREFIX/requirements.txt"
  else
    log "安裝缺少的 Python 依賴（不強制升級）"
    run "$venv_dir/bin/pip" install -r "$PREFIX/requirements.txt"
  fi
  run chown -R root:root "$venv_dir"
  run chmod -R a+rX,go-w "$venv_dir"
}

write_deploy_marker() {
  local marker="$MARKER_DIR/${SERVICE_NAME}.prefix"
  local canonical="$PREFIX"
  [[ -d "$PREFIX" ]] && canonical="$(cd -- "$PREFIX" && pwd -P)"
  run install -d -o root -g root -m 0755 "$MARKER_DIR"
  reject_symlink "$marker"
  if (( DRY_RUN )); then
    dry_note "write $canonical -> $marker (0644 root:root)"
    return 0
  fi
  printf '%s\n' "$canonical" >"$marker"
  chown root:root "$marker"
  chmod 0644 "$marker"
}

# ── 備份（依 config.toml 實際設定路徑備份）──────────────────────────────────
backup_state() {
  local stamp archive
  stamp="$(date +%Y%m%d-%H%M%S)"
  archive="$BACKUP_DIR/${SERVICE_NAME}-${stamp}.tar.gz"
  local -a targets=()
  local raw resolved

  for raw in "$CONFIG_FILE" "$CFG_STATE_FILE" "$CFG_TELEGRAM_STATE_FILE" "$CFG_STORAGE_STATE"; do
    [[ -n "$raw" ]] || continue
    if [[ "$raw" == /* ]]; then
      resolved="$raw"
    else
      resolved="$PREFIX/$raw"
    fi
    if [[ -f "$resolved" && ! -L "$resolved" ]]; then
      targets+=("$resolved")
    fi
  done

  if (( ${#targets[@]} == 0 )); then
    ok "沒有需要備份的既有設定或狀態檔，跳過備份。"
    return 0
  fi
  log "備份設定與狀態到：$archive"
  run install -d -o root -g root -m 0700 "$BACKUP_DIR"
  if (( DRY_RUN )); then
    dry_note "tar -czf $archive ${targets[*]} && chmod 0600 $archive"
  else
    ( umask 077; tar -czf "$archive" "${targets[@]}" )
    chmod 0600 "$archive"
    ok "備份完成：$archive（權限 0600）"
  fi
}

# ── systemd unit 先驗證再替換 ────────────────────────────────────────────────
install_unit() {
  local unit_path="/etc/systemd/system/${SERVICE_NAME}.service"
  local exec_start="$PREFIX/.venv/bin/python $PREFIX/bahamut_auto_bump.py --config $CONFIG_FILE"

  if [[ "$CFG_HEADLESS" == "false" ]]; then
    exec_start="$XVFB_BIN -a -s \"-screen 0 $XVFB_SCREEN\" $exec_start"
    log "偵測到 headless=false，自動以 xvfb-run（$XVFB_SCREEN）包裝 ExecStart"
  else
    log "偵測到 headless=true，直接以 .venv/bin/python 啟動"
  fi

  local tmp_dir tmp_unit
  tmp_dir="$(mktemp -d)"
  TMP_PATHS+=("$tmp_dir")
  tmp_unit="$tmp_dir/${SERVICE_NAME}.service"
  cat >"$tmp_unit" <<EOF
[Unit]
Description=Bahamut daily auto bump
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$PREFIX
Environment=HOME=$PREFIX
ExecStart=$exec_start
Restart=always
RestartSec=30
TimeoutStopSec=60
User=$SERVICE_USER
Group=$SERVICE_GROUP
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$PREFIX

[Install]
WantedBy=multi-user.target
EOF

  if (( DRY_RUN )); then
    dry_note "systemd-analyze verify <rendered-unit>"
    dry_note "install -o root -g root -m 0644 <rendered-unit> $unit_path"
    printf '  \033[2m--- unit 預覽 ---\033[0m\n'
    sed 's/^/  /' "$tmp_unit"
    dry_note "systemctl daemon-reload"
    return 0
  fi

  if command -v systemd-analyze >/dev/null 2>&1; then
    systemd-analyze verify "$tmp_unit" || die "systemd-analyze verify 失敗，已中止安裝 unit，保留原有設定。"
  fi
  reject_symlink "$unit_path"
  run install -o root -g root -m 0644 "$tmp_unit" "$unit_path"
  run systemctl daemon-reload
  ok "已驗證並安裝 $unit_path"
}

print_next_steps() {
  printf '\n'
  log "後續建議步驟："
  if [[ "$CFG_ENGINE" == "cloakbrowser" ]]; then
    printf '  1. 以服務帳號登入 CloakBrowser 授權金鑰（若尚未設定）：\n'
    printf '     sudo -u %s -H %s/.venv/bin/python -m cloakbrowser login\n' "$SERVICE_USER" "$PREFIX"
    if ! check_windows_fonts >/dev/null 2>&1; then
      printf '  2. 補裝 Windows 核心字型以消除 Linux 偽裝 Windows 的字型指紋差異（詳見 deploy/README.md）。\n'
    fi
  fi
  if [[ -n "$CFG_USER_DATA_DIR" ]]; then
    printf '  • 若需要人工通過驗證並初始化設定檔：\n'
    printf '    sudo -u %s -H %s/.venv/bin/python %s/bahamut_auto_bump.py --config %s --manual-login\n' \
      "$SERVICE_USER" "$PREFIX" "$PREFIX" "$CONFIG_FILE"
  fi
  printf '  • 檢查服務狀態（安全欄位，不外洩代理參數）：\n'
  printf '    bash %s/deploy/install.sh status\n' "$PREFIX"
}

cmd_install() {
  need_linux
  need_root
  check_source
  validate_system_python_for_service
  if [[ -e "$CONFIG_FILE" ]]; then
    reject_symlink "$CONFIG_FILE"
    read_nonsecret_config "$CONFIG_FILE" || die "既有設定檔 $CONFIG_FILE 無法解析，已中止安裝。"
  fi
  install_sysdeps
  validate_xvfb_ready
  ensure_account
  ensure_dirs
  sync_source
  ensure_config
  if [[ -e "$CONFIG_FILE" ]]; then
    read_nonsecret_config "$CONFIG_FILE" || die "設定檔 $CONFIG_FILE 無法解析。"
  elif (( DRY_RUN )); then
    read_nonsecret_config "$SOURCE_DIR/config.example.toml" || die "範例設定檔 $SOURCE_DIR/config.example.toml 無法解析。"
  fi
  validate_xvfb_ready
  ensure_venv
  install_unit
  write_deploy_marker
  if (( DO_START )); then
    run systemctl enable --now "${SERVICE_NAME}.service"
  else
    run systemctl enable "${SERVICE_NAME}.service"
    ok "已指定 --no-start，僅啟用開機自啟而不立即啟動。"
  fi
  print_next_steps
}

cmd_update() {
  need_linux
  need_root
  check_source
  # 先完成所有前置檢查，避免先停掉正常運作的服務卻中途失敗
  validate_system_python_for_service
  if [[ -e "$CONFIG_FILE" ]]; then
    reject_symlink "$CONFIG_FILE"
    read_nonsecret_config "$CONFIG_FILE" || die "設定檔 $CONFIG_FILE 解析失敗，已中止更新（服務維持原狀）。"
  fi
  if (( SKIP_SYSDEPS )); then
    validate_xvfb_ready
  fi

  if (( DO_GIT_PULL )); then
    [[ -d "$SOURCE_DIR/.git" ]] || die "--git-pull 需要 $SOURCE_DIR 是 git repository。"
    log "拉取最新程式碼（git pull --ff-only）"
    run git -C "$SOURCE_DIR" pull --ff-only
  fi

  local was_active=0
  if ! (( DRY_RUN )) && systemctl is-active --quiet "${SERVICE_NAME}.service" 2>/dev/null; then
    was_active=1
    log "停止服務：${SERVICE_NAME}.service"
    run systemctl stop "${SERVICE_NAME}.service"
    SERVICE_STOPPED_BY_UPDATE=1
  elif (( DRY_RUN )); then
    dry_note "systemctl stop ${SERVICE_NAME}.service（若正在執行）"
  fi

  backup_state
  install_sysdeps
  validate_xvfb_ready
  ensure_account
  ensure_dirs
  sync_source
  ensure_config
  if [[ -e "$CONFIG_FILE" ]]; then
    read_nonsecret_config "$CONFIG_FILE" || die "設定檔 $CONFIG_FILE 解析失敗。"
  elif (( DRY_RUN )); then
    read_nonsecret_config "$SOURCE_DIR/config.example.toml" || die "範例設定檔 $SOURCE_DIR/config.example.toml 無法解析。"
  fi
  validate_xvfb_ready
  ensure_venv
  install_unit
  write_deploy_marker

  if (( DO_START )) && (( was_active || DRY_RUN )); then
    run systemctl restart "${SERVICE_NAME}.service"
    SERVICE_STOPPED_BY_UPDATE=0
  elif (( DO_START )); then
    run systemctl start "${SERVICE_NAME}.service"
    SERVICE_STOPPED_BY_UPDATE=0
  else
    SERVICE_STOPPED_BY_UPDATE=0
    ok "已指定 --no-start，未重啟服務。"
  fi
  print_next_steps
}

cmd_status() {
  need_linux
  log "服務狀態（僅顯示安全欄位，不傾印程序參數與原始日誌）：${SERVICE_NAME}.service"
  systemctl show "${SERVICE_NAME}.service" \
    -p Id -p LoadState -p ActiveState -p SubState -p UnitFileState \
    -p MainPID -p ExecMainStartTimestamp -p Result --no-pager || true
  printf '\n  提示：若需檢視日誌請另行執行 journalctl -u %s.service -n 50 --no-pager\n' "$SERVICE_NAME"
}

cmd_uninstall() {
  need_linux
  need_root
  local unit_path="/etc/systemd/system/${SERVICE_NAME}.service"
  local marker="$MARKER_DIR/${SERVICE_NAME}.prefix"

  if (( PURGE_DATA )); then
    [[ -f "$marker" && ! -L "$marker" ]] || die "找不到 root 部署紀錄 $marker，基於安全原則拒絕執行 --purge-data（避免誤刪系統目錄）。"
    local recorded canonical
    recorded="$(cat "$marker")"
    canonical="$(cd -- "$PREFIX" 2>/dev/null && pwd -P || echo "$PREFIX")"
    [[ -n "$recorded" && "$recorded" == "$canonical" ]] || die "--prefix ($canonical) 與部署紀錄 ($recorded) 不符，拒絕執行 --purge-data。"
    if (( ! ASSUME_YES )) && (( ! DRY_RUN )); then
      printf '確定要刪除整個 %s（含 config.toml、state.json、瀏覽器設定檔）嗎？[y/N] ' "$canonical"
      local ans
      read -r ans
      [[ "$ans" =~ ^[Yy]$ ]] || die "已取消移除。"
    fi
  fi

  if ! (( DRY_RUN )); then
    if systemctl is-active --quiet "${SERVICE_NAME}.service" 2>/dev/null; then
      run systemctl stop "${SERVICE_NAME}.service"
    fi
    if systemctl is-active --quiet "${SERVICE_NAME}.service" 2>/dev/null; then
      die "服務 ${SERVICE_NAME}.service 仍在執行中，拒絕繼續移除。"
    fi
    systemctl disable "${SERVICE_NAME}.service" 2>/dev/null || true
  else
    dry_note "systemctl stop ${SERVICE_NAME}.service && systemctl disable ${SERVICE_NAME}.service"
  fi

  if [[ -e "$unit_path" ]] || (( DRY_RUN )); then
    reject_symlink "$unit_path"
    run rm -f -- "$unit_path"
  fi
  run systemctl daemon-reload

  if (( PURGE_DATA )); then
    run rm -rf -- "$PREFIX"
    run rm -f -- "$marker"
    ok "已移除服務與 $PREFIX。"
  else
    ok "已移除服務（已保留 $PREFIX 內的設定檔、狀態與瀏覽器資料）。"
  fi
}

main() {
  parse_args "$@"
  validate_paths
  case "$COMMAND" in
    check)     cmd_check ;;
    install)   cmd_install ;;
    update)    cmd_update ;;
    status)    cmd_status ;;
    uninstall) cmd_uninstall ;;
    *)         die "未知命令：$COMMAND" ;;
  esac
}

main "$@"
