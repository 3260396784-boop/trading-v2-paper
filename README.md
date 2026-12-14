# Trading v2 — 三市场虚拟盘（币安加密 + 美股 + 港股）

## 关电脑 24/7 云端免费运行（3 步上线）

1. **新建一个 GitHub 私有仓库（Private）**，例如 `trading-v2-paper`（不要勾选初始化 README）。
2. **在本目录执行以下 3 条命令推送代码**（把 `<你的用户名>` 换成你自己的 GitHub 用户名）：
   ```powershell
   cd C:\Users\32603\.gemini\antigravity\scratch\trading-v2
   git remote add origin https://github.com/<你的用户名>/trading-v2-paper.git
   git push -u origin main
   ```
3. **打开 GitHub 仓库的 `Actions` 页面**：
   - 点击左侧 **Paper #6 Cloud Runner (Binance + US + HK)** → 点 **Run workflow** 可立即手动跑一次测试；
   - 之后 GitHub 云端会**每小时第 5 分钟自动执行**，你关电脑也会 24/7 持续运行并自动更新账本。

## 手机随时看盘与推送通知

- **看最新持仓与净值**：打开 GitHub 手机 App 或网页，直接点开 [`state/DASHBOARD.md`](state/DASHBOARD.md) 即可看到三市场完整净值、持仓与突破观察表。
- **开平仓手机推送（可选）**：在 GitHub 仓库 `Settings -> Secrets and variables -> Actions` 里配置以下任一密钥，有新开仓/平仓/熔断时自动推送到手机：
  - Telegram：`TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`
  - 飞书 / 钉钉 / Discord：`WEBHOOK_URL`

## 紧急刹车（云端 & 本地通用）

- 在仓库根目录新建空文件 `STOP` → 只管已有持仓止损、**不再开新仓**；
- 在仓库根目录新建空文件 `KILL` → 立即跳过所有执行。
