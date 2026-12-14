# Trading v2 — 三市场虚拟盘（币安加密 + 美股 + 港股）

## 方案 A：GitLab.com 免费 24/7 云端定时运行（推荐）

GitLab 免费版每月提供 400 分钟免费云端运行额度，按 **每 4 小时跑一次**（`5 */4 * * *`）每月仅消耗约 180 分钟，完全免费且关电脑不断电。

1. **在 GitLab 新建空白私有项目**（`https://gitlab.com/projects/new#blank_project`）：
   - Project name：`trading-v2-paper`
   - Visibility Level：**Private**
   - 取消勾选 *Initialize repository with a README* → 点 **Create project**。
2. **创建一个可回写账本的 Token**（让云端每轮把最新 `paper_state.json`、`trades.csv`、`TRADE_REVIEWS.md` 存回仓库）：
   - 在项目左侧进 **Settings → Access Tokens**（若免费版限制项目 Token，可用个人头像 → **Preferences → Access Tokens**）
   - 勾选 `write_repository` 权限 → 生成并复制 Token；
   - 在项目左侧进 **Settings → CI/CD → Variables** → 新增变量：
     - Key：`GIT_PUSH_TOKEN`
     - Value：粘贴刚才的 Token（勾选 Masked）
3. **本地推送代码**：
   ```powershell
   cd C:\Users\32603\.gemini\antigravity\scratch\trading-v2
   git remote add origin https://gitlab.com/<你的GitLab用户名>/trading-v2-paper.git
   git push -u origin main
   ```
4. **开启云端定时任务**：
   - 项目左侧进 **Build → Pipeline schedules → New schedule**
   - Description：`Paper #6 Every 4 Hours`
   - Interval Pattern：选 Custom，填 `5 */4 * * *`（UTC 每 4 小时第 5 分钟执行）
   - Target branch：`main` → 保存后点播放按钮测试跑一次即可。

---

## 手机随时看盘与推送通知

- **看最新净值、持仓与逐笔复盘**：直接打开仓库里的 [`state/DASHBOARD.md`](state/DASHBOARD.md) 和 `state/TRADE_REVIEWS.md`。
- **开平仓手机推送（可选）**：在 CI/CD Variables 中添加：
  - Telegram：`TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`
  - 飞书 / 钉钉 / Discord：`WEBHOOK_URL`

## 紧急刹车（云端 & 本地通用）

- 在仓库根目录新建空文件 `STOP` → 只管已有持仓止损、**不再开新仓**；
- 在仓库根目录新建空文件 `KILL` → 立即跳过所有执行。
