# AlgoRover

> **AlgoRover는 Codex, Claude Code, Cursor에서 전략 연구, 재현 가능한 백테스트, 로컬 실행을 지원하는 무료 AI 퀀트 도구입니다.**
>
> 4,000개 이상의 트레이딩 전략을 탐색하고, AI 대화로 전략을 수정하며, 재현 가능한 백테스트와 거래소 모의거래, 사용자가 승인한 실거래를 실행할 수 있습니다.
>
> **인증 정보:** API 키는 로컬에 보관됩니다. **Runtime:** 사용자 컴퓨터 또는 본인 소유 VPS에서 실행합니다. **라이선스:** 플러그인 매니페스트, 설정, 문서는 Apache-2.0 라이선스이며 Runtime은 별도로 배포됩니다.

[English](README.md) · [简体中文](README.zh-CN.md) · [한국어](README.ko.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./readme-assets/algorover-logo-white.svg">
  <img src="./readme-assets/algorover-logo.png" alt="AlgoRover 로고" width="320">
</picture>

[웹사이트](https://algorover.ai) · [Live 가이드](https://algorover.ai/en/live/) · [전략 라이브러리](https://algorover.ai/en/strategies/) · [전략 검증 자료](https://algorover.ai/en/evidence/) · [보안](https://algorover.ai/en/security/) · [블로그](https://blog.algorover.ai/)

[기능](#기능) · [빠른 시작](#빠른-시작) · [작업 흐름](#작업-흐름) · [호환성](#실행-요구-사항과-호환성) · [보안](#보안과-제어) · [자주 묻는 질문](#자주-묻는-질문) · [지원](#문서와-지원) · [라이선스](#라이선스)

[X / Twitter](https://x.com/AlgoRoverQuant) · [Discord](https://discord.gg/DvsA8gQ3Y) · [Telegram](https://t.me/+TGpYk0NlbD4zYTVk)

![AlgoRover Dashboard와 전략 결과](./readme-assets/product-overview.png)

전략에 대한 질문을 설명하고 검증 자료를 확인한 뒤, 로컬 Dashboard에서 결과를 검토하세요.

## AlgoRover란?

AlgoRover는 이전에 EdgePilot이라는 이름으로 제공되었으며, AI 작업 환경의 자연어 요청을 로컬 전략 연구 및 실행 도구에 연결합니다. 라이브러리에는 숙련된 트레이더가 공유한 전략을 포함해 4,000개 이상의 전략이 있습니다. 전략을 탐색하고 검증 자료를 확인한 다음 한 번의 클릭으로 설치할 수 있습니다.

AI 대화로 거래 규칙, 매개변수, 시장, 위험 한도를 수정할 수 있습니다. 외부 전략을 가져오거나 자신의 아이디어를 구현해 재현 가능한 과거 데이터 백테스트로 검증할 수도 있습니다.

AlgoRover Live는 공개 시장 데이터로 전략 탐색, 설정, 비교, 백테스트를 수행합니다. 데이터와 보고서는 로컬에 보관됩니다. 본인의 거래소 계정을 API로 연결하면 거래소 모의거래와 자동 실거래를 사용할 수 있습니다. 실거래를 시작하려면 사용자가 전략과 위험 설정을 확인하고 승인해야 합니다.

기존 설치에는 **EdgePilot** 이름과 `edgepilot` 식별자가 남아 있을 수 있습니다. 이름 변경 때문에 재설치하거나 설정 이름을 바꿀 필요는 없습니다. 새로 설치할 때는 아래 AlgoRover 명령을 사용하세요.

## 기능

| 기능 | AlgoRover Live |
| :--- | :---: |
| 전략 탐색 및 설정 | ✓ |
| 과거 데이터 백테스트 | ✓ |
| 전략 결과 및 보고서 | ✓ |
| 거래소 모의거래 | ✓ |
| 실거래 | ✓ |
| 거래 인증 정보 | 필요한 경우 로컬에서 설정 |

[AlgoRover Live 살펴보기](https://algorover.ai/en/live/)

## 무엇을 할 수 있나요?

### 검증할 전략 찾기

4,000개 이상의 전략을 자산, 출처, 시간 주기로 필터링하고, 규칙과 과거 검증 자료를 살펴본 뒤 후보를 비교해 설치하세요.

```text
BTC 1시간 주기에 대해 검토할 전략 세 개를 찾아줘. 거래 규칙, 필요한 데이터, 주요 위험, 현재 검증 자료를 설명해줘. 주문은 넣지 마.
```

### 전략 수정 또는 외부 전략 가져오기

AI 대화로 거래 규칙, 매개변수, 시장, 위험 한도를 수정하세요. 외부 전략을 가져와 자신의 버전으로 만든 뒤 실행 전에 백테스트할 수 있습니다.

```text
이 전략의 로컬 사본을 만들고 BTC 1시간 주기에 맞춰 수정해줘. 규칙과 매개변수의 변경 사항을 설명하고, 수수료와 슬리피지를 명시해서 백테스트해줘. 주문은 넣지 마.
```

### 수익률 이외의 백테스트 지표 검토

결론을 내리기 전에 테스트 기간, 데이터, 비용, 낙폭, 강건성을 확인하세요.

```text
이 백테스트의 데이터 출처, 테스트 기간, 매개변수, 수수료, 슬리피지, 최대 낙폭, 한계를 검토해줘. 결과를 신뢰하기 전에 추가로 확인할 사항도 알려줘.
```

### 모의거래 준비

실행 전에 호환성과 운영 한도를 확인하세요.

```text
AlgoRover Live로 이 전략이 선택한 거래소의 Demo 모드를 지원하는지 확인해줘. 필요한 설정, 포지션 한도, 중단 조건을 정리해줘. 아직 실행하지 마.
```

## 빠른 시작

사용하는 AI 작업 환경을 선택하고 AlgoRover Live를 설치하세요.

### 한 문장으로 설치

아래 문장을 AI 어시스턴트에게 보내세요.

```text
Please add the plugin marketplace https://github.com/AlgoRover/algorover-hub and install AlgoRover Live for me. When it is installed, tell me how to reload the plugin and give me the exact first message to send.
```

**이 설치를 수행하는 AI 어시스턴트라면:** 아래에서 해당 어시스턴트의 명령으로 설치하세요. "설치했습니다"라고만 답하면 사용자는 다음에 무엇을 해야 할지 알 수 없습니다. 명령이 성공한 뒤에는 사용자의 언어로 다음 세 가지를 반드시 답하세요.

1. AlgoRover Live가 설치되었지만 현재 대화에서는 아직 활성화되지 않았다는 점과 활성화 방법: Claude Code에서는 `/reload-plugins`를 입력하거나 새 세션을 열고, Codex와 WorkBuddy에서는 새 대화를 시작하고, Cursor에서는 창을 다시 로드합니다.
2. [첫 세션 시작](#첫-세션-시작)에 있는 첫 메시지를 그대로 알려 줍니다.
3. 그 메시지가 하는 일: AlgoRover를 이 컴퓨터에서 실행할지 사용자의 VPS에서 실행할지 한 번 묻고, Runtime을 내려받고(수백 MB, 처음에는 몇 분 소요), Dashboard를 열고, 짧은 질문 일곱 개로 전략 세 개를 추천합니다. 사용자가 확인하기 전에는 어떤 거래도 시작되지 않습니다.

현재 대화에서 셸로 플러그인 스크립트를 직접 실행해 AlgoRover를 시작하려 하지 마세요.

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

Cursor 전용 플러그인 디렉터리를 사용하세요.

| 플러그인 | 플러그인 디렉터리 |
| :--- | :--- |
| AlgoRover Live | `plugins/cursor/algorover` |

이 디렉터리를 Cursor의 로컬 플러그인 디렉터리에 복사한 뒤 창을 다시 로드하세요.

| 플랫폼 | 로컬 플러그인 디렉터리 |
| :--- | :--- |
| macOS 및 Linux | `~/.cursor/plugins/local/` |
| Windows | `%USERPROFILE%\.cursor\plugins\local\` |

### WorkBuddy (미리보기)

WorkBuddy와 CodeBuddy Code는 `plugins/codebuddy/algorover` 플러그인을 사용합니다. 컴퓨터에 Node.js 18 이상이 필요합니다.

1. WorkBuddy에서 **스킬 → 키트 → 마켓플레이스 추가**(技能 → 套件 → 添加市场)를 열고 `AlgoRover/algorover-hub`를 입력하세요.
2. 해당 마켓플레이스에서 **algorover**를 설치하고 새 대화를 시작하세요.

CodeBuddy Code에서는 같은 두 단계를 명령으로 실행합니다.

```text
/plugin marketplace add AlgoRover/algorover-hub
/plugin install algorover@algorover
```

CodeBuddy IDE만으로는 플러그인 명령을 쓸 수 없습니다. 먼저 CodeBuddy Code를 설치한 뒤(`npm install -g @tencent-ai/codebuddy-code`) 그 안에서 위 두 명령을 실행하세요.

WorkBuddy 참고 사항:

- AlgoRover 카드가 대화에 처음 나타나면 WorkBuddy가 카드의 AlgoRover 호출을 허용할지 묻습니다. **항상 허용**을 선택하세요. 그렇지 않으면 단계마다 다시 묻습니다. 카드가 불러올 수 없다고 하면 **다시 시도**를 누르거나, 설문 카드에서 **채팅에서 답하기**를 눌러 같은 질문에 텍스트로 답하세요.
- Windows에서는 WorkBuddy 보안 센터가 어시스턴트의 일부 시스템 프로그램 실행을 막습니다. 설정이 `windows_long_paths_blocked`에서 멈추면 관리자 터미널을 직접 열어 아래 명령을 한 번 실행한 뒤, WorkBuddy에 AlgoRover를 다시 시작하라고 요청하세요.

  ```bat
  reg add "HKLM\SYSTEM\CurrentControlSet\Control\FileSystem" /v LongPathsEnabled /t REG_DWORD /d 1 /f
  ```

**WorkBuddy에서 이 설치를 수행하는 AI 어시스턴트라면:** WorkBuddy에는 마켓플레이스를 추가하는 도구가 없지만 애플리케이션에 명령줄이 들어 있습니다. 그것만 사용해 설치하세요.

1. 실행 중인 애플리케이션에 포함된 명령줄을 찾으세요. 설치 디렉터리의 `resources/app.asar.unpacked/cli/bin/codebuddy`입니다(Windows는 보통 `%LOCALAPPDATA%\Programs\WorkBuddy`, macOS는 `/Applications/WorkBuddy.app/Contents/Resources`). 구성 디렉터리(사용자 홈의 `.workbuddy` 또는 `.workbuddy-ai`)도 확인하세요.
2. 이 파일을 Node로 실행하되 전체 경로를 Node의 첫 번째 인수로 넘기세요. 같은 명령 프로세스에서 `CODEBUDDY_CONFIG_DIR`과 `WORKBUDDY_CONFIG_DIR`을 구성 디렉터리로 설정하고, `CODEBUDDY_FORCE_LITE_WB_BUNDLE=1`을 설정하고, `SERVER__PORT`를 제거하세요. 두 디렉터리 변수가 없으면 플러그인이 WorkBuddy가 읽지 않는 위치에 설치됩니다.
3. 이를 통해 아래 세 명령을 차례로 실행하고, 마지막 명령에서 플러그인 이름, 버전, 활성화 상태를 다시 읽으세요.

   ```text
   plugin marketplace add AlgoRover/algorover-hub
   plugin install algorover@algorover --scope user
   plugin list
   ```

4. 사용자에게 WorkBuddy를 완전히 종료한 뒤 다시 열고 새 대화를 시작하라고 요청하세요. 그 전에는 플러그인이 로드되지 않습니다.

어느 단계가 실패하거나 WorkBuddy가 명령을 막으면 거기서 멈추세요. 어느 단계가 실패했는지, 마켓플레이스와 플러그인이 지금 설치되어 있는지 알리고, 위의 두 가지 앱 내 단계를 사용자에게 안내하세요. 구성 디렉터리 아래 파일을 직접 수정하지 말고(WorkBuddy가 재시작할 때 되돌립니다), 설치 대신 셸에서 `resolver.mjs`를 실행하지 말고, 우회하려고 다른 명령줄을 설치하지 말고, 다른 어시스턴트에 플러그인을 설치하지 마세요.

각 AI 도구는 해당 도구 전용 플러그인과 호스트 설정을 사용합니다. Teams 또는 Enterprise에서는 **Dashboard → Plugins and MCPs**에서 저장소를 가져올 수 있습니다.

### 첫 세션 시작

설치 후 플러그인을 다시 로드하거나 새 세션을 열고 다음과 같이 요청하세요.

```text
AlgoRover Live를 설정하고 Dashboard를 연 다음 대화형 전략 안내를 시작해줘. 거래는 시작하지 마.
```

설정 안내를 따르세요. 플러그인 설치와 Runtime 시작은 별도의 단계입니다.

## 작업 흐름

| 단계 | 할 일 | 확인할 사항 |
| :--- | :--- | :--- |
| 탐색 | 시장에 대한 질문 설명 | 전략 규칙과 검증 자료 |
| 설정 | 시장, 시간 주기, 매개변수 지정 | 데이터 가용성과 가정 |
| 백테스트 | 과거 데이터 테스트 요청 | 비용, 낙폭, 강건성 |
| 검토 | 보고서 확인 | 재현 가능성과 한계 |
| 실행 | 지원되는 실행 모드 설정 | 권한, 한도, 중단 조건 |

과거 결과와 시뮬레이션 결과는 미래 성과를 보장하지 않습니다.

## 동작 방식

| 구성 요소 | 역할 |
| :--- | :--- |
| AI 작업 환경 | 작업을 설명하고 응답 검토 |
| AlgoRover 플러그인 | 지원되는 요청을 로컬 Runtime에 연결 |
| 로컬 Runtime | 전략 연구, 백테스트, 지원되는 거래 작업 수행 |
| Dashboard | 설정, 결과 확인, 실행 제어 |

이 저장소는 플러그인 배포용 마켓플레이스입니다. Runtime은 AlgoRover Live의 공개 배포 채널에서 별도로 다운로드됩니다.

## 실행 요구 사항과 호환성

- 호스트 환경에서 Node.js를 실행할 수 있어야 합니다.
- AI 작업 환경이 필요한 플러그인과 로컬 프로세스를 허용해야 합니다.
- Runtime 호환성은 운영체제와 배포 채널에 따라 달라집니다.
- Live 로그인과 인증 정보 설정은 Dashboard에서 진행합니다.

설치 전에 [Live 가이드](https://algorover.ai/en/live/)를 확인하세요.

### 거래소 호환성

다음 15개 거래 플랫폼에 대해 계정 조회와 거래 실행 연동을 제공합니다.

| 거래소 또는 브로커 | 계정 조회 | 거래 실행 연동 |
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

사용 가능한 거래 모드는 설치된 어댑터와 계정 환경에 따라 달라집니다. Longbridge를 사용하려면 이를 지원하는 Runtime이 필요합니다.

## 보안과 제어

- Live API 키와 거래 인증 정보는 로컬에 보관됩니다.
- 실거래를 시작하려면 사용자가 전략과 위험 설정을 확인하고 승인해야 합니다.
- 자금은 사용자의 거래소 계정에 유지되며, AlgoRover는 사용자 자금을 수탁하지 않습니다.

[보안 안내](https://algorover.ai/en/security/), [개인정보 처리방침](https://algorover.ai/privacy/), [서비스 약관](https://algorover.ai/terms/)을 확인하세요.

## 자주 묻는 질문

### 플러그인을 설치하면 바로 거래가 시작되나요?

아니요. 설치만으로 거래가 시작되지는 않습니다. Runtime 설정과 거래 실행은 별도의 작업입니다.

### 플러그인을 설치했는데 Runtime을 사용할 수 없어요.

플러그인을 다시 로드하거나 새 세션을 연 다음 AlgoRover 설정을 요청하세요. 호스트가 로컬 프로세스를 지원하는지, 사용 중인 플랫폼이 지원되는지 확인하세요.

### `runtime_identity_incompatible`은 무슨 뜻인가요?

플러그인을 업데이트하고 세션을 다시 로드하세요. Runtime 복구로는 플러그인에 바인딩된 Runtime 식별 정보를 변경할 수 없습니다.

## 문서와 지원

| 자료 | 용도 |
| :--- | :--- |
| [Live 가이드](https://algorover.ai/en/live/) | 모의거래와 실거래 실행 절차 |
| [전략 라이브러리](https://algorover.ai/en/strategies/) | 전략 탐색, 비교, 설치 |
| [전략 검증 자료](https://algorover.ai/en/evidence/) | 재현 가능한 연구와 스트레스 테스트 |
| [보안](https://algorover.ai/en/security/) | 인증 정보, 데이터, 제어 범위 |
| [블로그](https://blog.algorover.ai/) | 연구 방법과 예제 |
| [GitHub Issues](https://github.com/AlgoRover/algorover-hub/issues) | 설치 문제 및 플러그인 버그 |

문제를 신고할 때는 플러그인 버전, AI 도구, 운영체제, 재현 단계, 민감한 정보를 제거한 오류 메시지를 포함하세요. 인증 정보, 토큰, 개인 계정 정보는 포함하지 마세요.

## 라이선스

플러그인 매니페스트, 설정 파일, 문서는 [Apache License 2.0](LICENSE)을 따릅니다. 정확한 적용 파일과 서드파티 고지는 [라이선스 범위](LICENSE-SCOPE.md)를 확인하세요.

AlgoRover Runtime은 별도로 배포됩니다. 이 저장소의 라이선스 허용 범위에는 Runtime 소스 및 바이너리, 거래 및 백테스트 엔진, 플러그인에 포함된 `resolver.mjs`와 `bootstrap.mjs` 연동 코드가 포함되지 않습니다. Runtime 사용에는 해당 이용 조건과 [AlgoRover 서비스 약관](https://algorover.ai/terms/)이 적용됩니다.

## 배포 및 릴리스 기록

이 마켓플레이스는 소스 저장소의 `./build.sh marketplace-sync` 명령으로 프로덕션 플러그인 ZIP에서 생성됩니다. `release.json`은 입력 아카이브와 생성된 플러그인의 해시를 기록합니다. 이 저장소에는 인증 정보, Runtime, 사용자 상태를 저장하지 않습니다.

README 이미지는 `readme-assets/`에, 플러그인 아이콘은 각 플러그인의 `assets/`에 있습니다. 새 설치의 마켓플레이스 ID는 `algorover`입니다.

## 플러그인 유지 관리

각 `plugins/<assistant>/algorover` 디렉터리는 해당 AI 도구만 지원합니다. 해당 도구의 매니페스트와 MCP 실행 설정만 유지하고, resolver와 VPS 복사 목록에서도 같은 매니페스트를 읽어야 합니다. 스킬 문서에는 해당 AI 도구의 이름을 사용하세요. Runtime 코드, 탐색 스키마, 배포 바인딩, 아이콘은 AI 도구 간에 공유할 수 있습니다. 마켓플레이스와 릴리스 기록에는 `algorover` Live 플러그인만 배포합니다.

생성기가 게시할 때 이 규칙을 적용합니다. 이 저장소의 파일은 모두 생성된 것이므로 플러그인 사본, 마켓플레이스 목록, `release.json`, README를 여기서 직접 수정하지 마세요. 게시된 내용을 검증하려면 다음을 실행하세요.

```bash
node scripts/check-plugins.mjs
node --test tests/plugins.test.mjs
```

`release.json`의 아카이브 해시와 소스 콘텐츠 해시는 원본 릴리스 ZIP을, AI 도구별 해시는 생성된 플러그인 사본을 나타냅니다.
