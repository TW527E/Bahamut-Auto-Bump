# Linux systemd 自動部署與環境檢測

這個目錄提供 **systemd system service** 的自動化部署、環境檢測與更新腳本 [`install.sh`](install.sh)。設計參考 [TW527E/Wherry](https://github.com/TW527E/Wherry)，所有變更操作皆支援 `--dry-run`，且**絕不會覆寫既有的 `config.toml`、`state.json`、`bahamut-session.json` 或瀏覽器設定檔**，也不會印出任何密碼、Token 或授權金鑰。

## 快速指令

```bash
# 1. 唯讀環境檢測（不需要 root）：檢查 Python、.venv、Xvfb、Windows 字型、CloakBrowser 授權
bash deploy/install.sh check

# 2. 先預覽安裝計畫（不改動系統）
sudo bash deploy/install.sh install --dry-run

# 3. 首次安裝：自動安裝缺漏系統套件、建立 bahamut-bump 帳號與 .venv、產生 unit 並啟動
sudo bash deploy/install.sh install

# 4. 自動更新（可加 --git-pull）：先 0600 備份設定與狀態，再同步程式、升級套件與 unit 並重啟
sudo bash deploy/install.sh update --git-pull

# 5. 安全顯示服務狀態（僅輸出 systemd 狀態欄位，不傾印程序參數與原始日誌）
bash deploy/install.sh status

# 6. 移除服務（預設保留 config.toml 與資料；要一併刪除才加 --purge-data --yes）
sudo bash deploy/install.sh uninstall
```

## 自動環境檢測會做什麼？

- **自動偵測 `headless` 與 Xvfb**：讀取 `config.toml` 的 `[browser] headless`。當 `headless = false` 時，自動檢查並安裝 `xvfb`，且在 systemd unit 的 `ExecStart` 自動加上：
  ```text
  /usr/bin/xvfb-run -a -s "-screen 0 1920x1080x24"
  ```
  確保無螢幕伺服器呈現正常的 `1920x1080` 24-bit 桌面螢幕，而不是預設偏小的解析度。若之後改回 `headless = true`，執行 `sudo bash deploy/install.sh update` 會自動移除 `xvfb-run`。
- **權限邊界與防誤刪**：程式碼、`.venv` 與部署紀錄皆由 `root:root` 擁有，所有特權操作拒絕 symlink；僅同步明確的應用程式檔案清單，絕不刪除目標目錄中的自訂設定檔或瀏覽器設定檔。`uninstall --purge-data` 會核對 `/etc/bahamut-auto-bump/<service>.prefix` 的 root 部署紀錄並確認服務已停止後才允許刪除。
- **更新前先檢查與備份**：`update` 會先完成系統 Python、`xvfb-run` 與 `config.toml` 解析驗證，確認沒問題才停止服務，再依 `config.toml` 實際設定路徑將設定與狀態打包至 `/var/backups/bahamut-auto-bump/`（權限 `0600`）；新 unit 亦會先通過 `systemd-analyze verify` 才替換既有檔案。
- **CloakBrowser 專屬檢查**：
  - 檢查 `cloakbrowser>=0.7.3` 與 `geoip2` / `socksio`（啟用 `geoip = true` 時用於自動解析代理出口 IP 並偽裝 WebRTC IP）。
  - 檢查 `license.key` 或 `CLOAKBROWSER_LICENSE_KEY`。
  - 檢查 Linux 是否已安裝關鍵 Windows 核心字型（見下節）。
  - 若偵測到 `engine = "cloakbrowser"` 但 `user_data_dir` 仍指向舊的 `chrome-profile`，會提示改用獨立的 `cloakbrowser-profile`。

## Linux 補裝 Windows 核心字型（CloakBrowser 強烈建議）

CloakBrowser 在 Linux 上預設以 Windows 指紋運作（`--fingerprint-platform=windows`），但字型清單來自宿主 Linux。若缺少 `Segoe UI`、`Calibri`、`Consolas`、`Courier New` 等 Windows 字型，字型指紋檢測容易出現矛盾。

- **Debian / Ubuntu**：
  ```sh
  sudo apt-get update
  sudo apt-get install -y fontconfig cabextract ttf-mscorefonts-installer
  fc-cache -f -v
  ```
  若需要完整的 Windows 系統字型（含 `Segoe UI`、`Calibri`、`Consolas`），可從合法的 Windows 授權環境複製 `segoeui*.ttf`、`calibri*.ttf`、`consola*.ttf`、`cour*.ttf` 至 `/usr/local/share/fonts/windows/` 後執行 `sudo fc-cache -f -v`。
- **Arch Linux**：
  可透過 AUR 安裝 `ttf-ms-win11-auto` 或手動放入 `/usr/local/share/fonts/windows/` 並執行 `sudo fc-cache -f -v`。

完成後可執行 `bash deploy/install.sh check` 確認字型檢查顯示通過。

## 首次部署後的兩個手動步驟

1. **登入 CloakBrowser 授權金鑰**（以服務帳號執行，儲存在 `/opt/Bahamut-Auto-Bump/.cloakbrowser/`）：
   ```sh
   sudo -u bahamut-bump -H /opt/Bahamut-Auto-Bump/.venv/bin/python -m cloakbrowser login
   ```
2. **人工通過驗證並初始化設定檔**（搭配 `user_data_dir = "/opt/Bahamut-Auto-Bump/cloakbrowser-profile"`，可用 `ssh -X` 或 VNC）：
   ```sh
   sudo -u bahamut-bump -H /opt/Bahamut-Auto-Bump/.venv/bin/python \
     /opt/Bahamut-Auto-Bump/bahamut_auto_bump.py --config /opt/Bahamut-Auto-Bump/config.toml --manual-login
   ```

## 常用選項

`--source`、`--prefix`、`--config`、`--service`、`--user`、`--group`、`--backup-dir`、`--xvfb-screen`、`--git-pull`、`--skip-sysdeps`、`--no-upgrade-deps`、`--no-start`、`--purge-data`、`--dry-run`、`--yes`。完整說明見 `bash deploy/install.sh --help`。
