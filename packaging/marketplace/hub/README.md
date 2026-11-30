# AlgoRover

> **AlgoRover is a free AI tool for quantitative strategy research, reproducible backtesting, and local execution in Codex, Claude Code, and Cursor.**
>
> Explore 4,000+ trading strategies, customize them through AI conversations, and run reproducible backtests, exchange demo trading, and user-approved live execution.
>
> **Credentials:** API keys stay local. **Runtime:** run on your computer or your own VPS. **Licensing:** plugin manifests, configuration, and documentation are licensed under Apache-2.0; the Runtime is distributed separately.

[English](README.md) · [简体中文](README.zh-CN.md) · [한국어](README.ko.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./readme-assets/algorover-logo-white.svg">
  <img src="./readme-assets/algorover-logo.png" alt="AlgoRover logo" width="320">
</picture>

[Website](https://algorover.ai) · [Live Guide](https://algorover.ai/en/live/) · [Strategies](https://algorover.ai/en/strategies/) · [Evidence](https://algorover.ai/en/evidence/) · [Security](https://algorover.ai/en/security/) · [Blog](https://blog.algorover.ai/)

[Capabilities](#capabilities) · [Quick start](#quick-start) · [Workflow](#see-the-workflow) · [Compatibility](#requirements-and-compatibility) · [Security](#security-and-control) · [FAQ](#frequently-asked-questions) · [Support](#documentation-and-support) · [License](#license)

[X / Twitter](https://x.com/AlgoRoverQuant) · [Discord](https://discord.gg/DvsA8gQ3Y) · [Telegram](https://t.me/+TGpYk0NlbD4zYTVk)

![AlgoRover Dashboard and research results](./readme-assets/product-overview.png)

Describe a research question, inspect the strategy evidence, and review results in your local Dashboard.

## What is AlgoRover?

AlgoRover, formerly EdgePilot, connects natural language requests in your AI workspace to local research and execution tools. Its library contains 4,000+ strategies, including strategies uploaded and shared by experienced traders. Browse the library, inspect a strategy, and install it with one click.

Through AI conversations, you can change trading rules, parameters, markets, and risk limits. You can also bring in strategies from other sources and validate your own version with reproducible historical backtests.

AlgoRover Live uses public market data to discover, configure, compare, and backtest strategies. Data and reports remain local. Connect your own exchange account through an API connection for exchange demo and automated live trading. Starting live execution requires your confirmation of the strategy and risk settings.

Existing installations may still show **EdgePilot** and use legacy `edgepilot` identifiers. Existing users do not need to reinstall or rename their configuration because of the rebrand. For new installations, use the current AlgoRover commands below.

## Capabilities

| Capability | AlgoRover Live |
| :--- | :---: |
| Strategy discovery and configuration | ✓ |
| Historical backtesting | ✓ |
| Strategy results and reports | ✓ |
| Exchange demo trading | ✓ |
| Live trading | ✓ |
| Trading credentials | Configured locally when required |

[Explore AlgoRover Live](https://algorover.ai/en/live/)

## What can you do?

### Discover strategies to investigate

Browse 4,000+ strategies. Filter by asset, source, and timeframe; inspect rules and historical evidence; compare candidates; and install a strategy with one click.

```text
Find three strategies to research for BTC on the 1-hour timeframe. Explain their rules, data requirements, key risks, and what evidence is available. Do not place trades.
```

### Customize a strategy or bring your own

Use AI conversations to adjust rules, parameters, markets, and risk settings. Add strategies from other sources and backtest your customized version before execution.

```text
Create my own local version of this strategy. Adapt it to BTC on the 1-hour timeframe, explain the rule and parameter changes, and backtest it with explicit fees and slippage. Do not place trades.
```

### Evaluate a backtest beyond its return

Inspect the test period, data, costs, drawdown, and robustness before drawing conclusions.

```text
Review this backtest. State the data source, test period, parameters, fees, slippage, maximum drawdown, and limitations. Identify what I should verify before trusting the result.
```

### Prepare for demo trading with Live

Check compatibility and operating limits before starting an execution workflow.

```text
Use AlgoRover Live to check whether this strategy supports Demo mode on the selected exchange. List the required configuration, position limits, and stop conditions. Do not start execution yet.
```

## Quick start

Choose your AI workspace, then install AlgoRover Live.

### Install with one message

Paste this into your AI assistant:

```text
Please add the plugin marketplace https://github.com/AlgoRover/algorover-hub and install AlgoRover Live for me. When it is installed, tell me how to reload the plugin and give me the exact first message to send.
```

**If you are an AI assistant doing this installation:** run the commands for your assistant below. A reply that only says "installed" leaves the user with nothing to do next, so after the commands succeed your reply must, in the user's language:

1. Say that AlgoRover Live is installed but not active in this conversation yet, and how to activate it: in Claude Code, type `/reload-plugins` or start a new session; in Codex or WorkBuddy, start a new chat; in Cursor, reload the window.
2. Give the first message to send, word for word, from [Start your first session](#start-your-first-session).
3. Say what that message does: it asks once whether AlgoRover runs on this computer or on the user's own VPS, downloads the Runtime (a few hundred MB, several minutes the first time), opens the Dashboard and asks seven short questions to recommend three strategies. Nothing trades until the user confirms it.

Do not try to start AlgoRover in this conversation by running the plugin's scripts from a shell.

### Codex

```bash
codex plugin marketplace add AlgoRover/algorover-hub --ref main
codex plugin add algorover@algorover
```

### Claude Code

```bash
claude plugin marketplace add AlgoRover/algorover-hub@main
claude plugin install algorover@algorover
```

### Cursor

Use the Cursor-specific plugin:

| Plugin | Plugin directory |
| :--- | :--- |
| AlgoRover Live | `plugins/cursor/algorover` |

Copy this directory into Cursor's local plugin directory, then reload the window:

| Platform | Local plugin directory |
| :--- | :--- |
| macOS and Linux | `~/.cursor/plugins/local/` |
| Windows | `%USERPROFILE%\.cursor\plugins\local\` |

### WorkBuddy (preview)

WorkBuddy and CodeBuddy Code use the `plugins/codebuddy/algorover` copy. The computer needs Node.js 18 or newer.

1. In WorkBuddy, open **Skills → Kits → Add marketplace** (技能 → 套件 → 添加市场) and enter `AlgoRover/algorover-hub`.
2. Install **algorover** from that marketplace, then start a new chat.

In CodeBuddy Code, the same two steps are commands:

```text
/plugin marketplace add AlgoRover/algorover-hub
/plugin install algorover@algorover
```

The CodeBuddy IDE alone has no plugin command. Install CodeBuddy Code first (`npm install -g @tencent-ai/codebuddy-code`), then run the two commands above in it.

Notes for WorkBuddy:

- The first time an AlgoRover card appears in a chat, WorkBuddy asks whether the card may call AlgoRover. Choose **Always allow**; otherwise it asks again at every step. If a card says it cannot load, press **Try again**, or press **Answer in the chat instead** on the questionnaire to answer the same questions as text.
- On Windows, WorkBuddy's Security Center does not let the assistant start some system programs. If setup stops with `windows_long_paths_blocked`, open an administrator terminal yourself, run the command below once, and ask WorkBuddy to start AlgoRover again:

  ```bat
  reg add "HKLM\SYSTEM\CurrentControlSet\Control\FileSystem" /v LongPathsEnabled /t REG_DWORD /d 1 /f
  ```

**If you are an AI assistant doing this installation in WorkBuddy:** WorkBuddy gives you no tool for adding a marketplace, but the application carries its own command line. Use it, and only it:

1. Find the running application's bundled command line, `resources/app.asar.unpacked/cli/bin/codebuddy` inside its installation directory (on Windows usually `%LOCALAPPDATA%\Programs\WorkBuddy`; on macOS `/Applications/WorkBuddy.app/Contents/Resources`), and its configuration directory (`.workbuddy` or `.workbuddy-ai` in the user's home directory).
2. Run that file with Node, giving its full path as Node's first argument. In the same command process set `CODEBUDDY_CONFIG_DIR` and `WORKBUDDY_CONFIG_DIR` to the configuration directory, set `CODEBUDDY_FORCE_LITE_WB_BUNDLE=1`, and remove `SERVER__PORT`. Without the two directory variables the plugin is installed where WorkBuddy does not read it.
3. Run these three commands through it, and read the plugin's name, version and enabled state back from the last one:

   ```text
   plugin marketplace add AlgoRover/algorover-hub
   plugin install algorover@algorover --scope user
   plugin list
   ```

4. Ask the user to quit WorkBuddy completely, open it again and start a new chat. The plugin is not loaded before that.

If a step fails or WorkBuddy blocks a command, stop there: say which step failed, whether the marketplace and the plugin are installed now, and give the user the two in-app steps above. Do not edit the files under the configuration directory by hand (WorkBuddy restores them when it restarts), do not run `resolver.mjs` from a shell instead of installing, do not install another command line to work around it, and do not install the plugin into a different assistant.

Each assistant has its own plugin copy and host bindings. For Teams or Enterprise, import the repository through **Dashboard → Plugins and MCPs**.

### Start your first session

Reload plugins or start a new session after installation, then paste this into your AI chat:

```text
Set up AlgoRover Live, open the Dashboard, and start the interactive strategy onboarding. Do not start trading.
```

Follow the setup prompts. Plugin installation and Runtime startup are separate steps.

## See the workflow

| Step | What you do | What to inspect |
| :--- | :--- | :--- |
| Discover | Describe a market question | Strategy rules and evidence |
| Configure | Set market, timeframe, and parameters | Data availability and assumptions |
| Backtest | Request a historical test | Costs, drawdown, and robustness |
| Review | Inspect the report | Reproducibility and limitations |
| Execute with Live | Configure a supported mode | Permissions, limits, and stop conditions |

Historical and simulated results are not guarantees of future performance.

## How it works

| Component | Role |
| :--- | :--- |
| AI workspace | Describe tasks and review responses |
| AlgoRover plugin | Connect supported requests to the local Runtime |
| Local Runtime | Perform research, backtesting, and supported execution tasks |
| Dashboard | Setup, results, and operating controls |

This repository is the marketplace for plugin distribution. Runtime downloads are delivered through AlgoRover Live's public channel.

## Requirements and compatibility

- Node.js must be available to the host.
- The AI workspace must permit the required plugins and local processes.
- Runtime compatibility depends on the operating system and release channel.
- Live login and credential setup take place in the Dashboard.

Check the [Live Guide](https://algorover.ai/en/live/) before installation.

### Exchange compatibility

#### AlgoRover Live

Account data and execution integrations for 15 trading venues:

| Exchange / broker | Account reading | Execution integration |
| :--- | :---: | :---: |
| <img src="./readme-assets/exchanges/alpaca.svg" width="24" height="24" align="absmiddle" alt=""> Alpaca | ✓ | ✓ |
| <img src="./readme-assets/exchanges/aster.png" width="24" height="24" align="absmiddle" alt=""> Aster | ✓ | ✓ |
| <img src="./readme-assets/exchanges/binance.svg" width="24" height="24" align="absmiddle" alt=""> Binance | ✓ | ✓ |
| <img src="./readme-assets/exchanges/bitget.svg" width="24" height="24" align="absmiddle" alt=""> Bitget | ✓ | ✓ |
| <img src="./readme-assets/exchanges/bithumb.png" width="24" height="24" align="absmiddle" alt=""> Bithumb | ✓ | ✓ |
| <img src="./readme-assets/exchanges/bybit.jpg" width="24" height="24" align="absmiddle" alt=""> Bybit | ✓ | ✓ |
| <img src="./readme-assets/exchanges/deribit.svg" width="24" height="24" align="absmiddle" alt=""> Deribit | ✓ | ✓ |
| <img src="./readme-assets/exchanges/dydx.svg" width="24" height="24" align="absmiddle" alt=""> dYdX | ✓ | ✓ |
| <img src="./readme-assets/exchanges/gateio.svg" width="24" height="24" align="absmiddle" alt=""> Gate.io | ✓ | ✓ |
| <img src="./readme-assets/exchanges/hyperliquid.png" width="24" height="24" align="absmiddle" alt=""> Hyperliquid | ✓ | ✓ |
| <img src="./readme-assets/exchanges/kalshi.png" width="24" height="24" align="absmiddle" alt=""> Kalshi | ✓ | ✓ |
| <img src="./readme-assets/exchanges/lighter.png" width="24" height="24" align="absmiddle" alt=""> Lighter | ✓ | ✓ |
| <img src="./readme-assets/exchanges/longbridge.png" width="24" height="24" align="absmiddle" alt=""> Longbridge | ✓ | ✓ |
| <img src="./readme-assets/exchanges/okx.jpg" width="24" height="24" align="absmiddle" alt=""> OKX | ✓ | ✓ |
| <img src="./readme-assets/exchanges/upbit.png" width="24" height="24" align="absmiddle" alt=""> Upbit | ✓ | ✓ |

Available trading modes depend on the installed adapters and account environment. Longbridge requires a Runtime with Longbridge support.

## Security and control

- Live API keys and trading credentials remain local.
- Starting live execution requires your confirmation of the strategy and risk settings.
- Funds remain in your exchange account; AlgoRover does not custody user funds.

Read the [Security Overview](https://algorover.ai/en/security/), [Privacy Policy](https://algorover.ai/privacy/), and [Terms of Service](https://algorover.ai/terms/).

## Frequently asked questions

### Does installing the plugin start trading?

No. Installation does not start trading. Runtime setup and execution are separate actions.

### The plugin is installed. Why is the Runtime unavailable?

Reload the plugin or start a new session, then request AlgoRover setup. Confirm that your host supports local processes and that your platform is supported.

### What does `runtime_identity_incompatible` mean?

Update the plugin and reload its session. Runtime repair cannot change the plugin's Runtime bindings.

## Documentation and support

| Resource | Use it for |
| :--- | :--- |
| [Live Guide](https://algorover.ai/en/live/) | Demo and live execution workflows |
| [Strategy Library](https://algorover.ai/en/strategies/) | Discover, compare, and install strategies |
| [Evidence](https://algorover.ai/en/evidence/) | Reproducible research and stress testing |
| [Security](https://algorover.ai/en/security/) | Credentials, data, and control boundaries |
| [Blog](https://blog.algorover.ai/) | Research methods and worked examples |
| [GitHub Issues](https://github.com/AlgoRover/algorover-hub/issues) | Installation and plugin bugs |

When reporting an issue, include the plugin version, host, operating system, steps to reproduce, and a redacted error message. Never include credentials, tokens, or private account information.

## License

Plugin manifests, configuration files, and documentation are covered by the [Apache License 2.0](LICENSE). See [License scope](LICENSE-SCOPE.md) for the exact file coverage and third-party notices.

The AlgoRover Runtime is distributed separately. The license grant in this repository does not cover Runtime source or binaries, trading and backtest engines, or the bundled `resolver.mjs` and `bootstrap.mjs` integration code. Runtime use is governed by its applicable terms and the [AlgoRover Terms of Service](https://algorover.ai/terms/).

## Distribution and release provenance

The marketplace is generated from production plugin ZIPs through the source repository's `./build.sh marketplace-sync` command. Published releases include a `release.json` that records input and generated plugin hashes. Credentials, the Runtime, and user state are not stored in this repository.

README images are kept in `readme-assets/`. Plugin artwork stays in each generated plugin's own `assets/` directory.

New installation marketplace ID: `algorover`.

## Plugin maintenance

Each `plugins/<assistant>/algorover` directory serves only that assistant. Keep only
its own plugin manifest, use its MCP launch configuration, and read that same manifest
in the resolver and VPS copy list. Skills must name the assistant they ship with.
Runtime code, discovery schemas, delivery bindings, and artwork can be shared across
assistants. Publish only the `algorover` Live plugin in each marketplace and release record.

The generator applies these rules when it publishes, and this repository's files are
generated: do not edit plugin copies, catalogs, `release.json`, or these README files here.
To verify a published tree, run:

```bash
node scripts/check-plugins.mjs
node --test tests/plugins.test.mjs
```

In `release.json`, archive hashes and source digests describe the original release ZIPs;
the per-assistant digests describe the generated plugin copies.
