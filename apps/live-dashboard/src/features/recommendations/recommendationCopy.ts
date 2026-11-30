export type RecommendationLocale = "en" | "ko" | "zh-CN" | "zh-TW"

type Copy = {
	progress: string
	back: string
	submit: string
	finding: string
	results: string
	resultIntro: string
	retry: string
	install: string
	installed: string
	installing: string
	disclaimer: string
	limitedDifference: string
	aiTitle: string
	aiHint: string
	reviewTitle: string
	questions: Array<{ title: string; hint: string; options: Array<{ label: string; hint: string }> }>
}

export const recommendationCopy: Record<RecommendationLocale, Copy> = {
	en: {
		progress: "Step {{step}} of 8",
		back: "Back",
		submit: "Find my matches",
		finding: "Matching your preferences against published evidence…",
		results: "Your strategy matches",
		resultIntro:
			"Compare all three. Best fit is the primary recommendation; the other cards show a steadier and a more aggressive alternative.",
		retry: "Change answers",
		install: "Install exact version",
		installed: "Installed",
		installing: "Installing…",
		disclaimer: "Backtests are historical research, not a promise of future performance or principal protection.",
		limitedDifference: "The three available choices currently have limited risk differentiation.",
		aiTitle: "Your preferences are ready to match",
		aiHint: "We'll compare your seven choices with published evidence and return three distinct strategies.",
		reviewTitle: "Your preferences",
		questions: [
			{
				title: "How should the strategy seek profit?",
				hint: "Choose the broad behavior you prefer.",
				options: [
					{ label: "Follow trends", hint: "Participate while a move continues" },
					{ label: "Trade reversals", hint: "Look for prices to turn back" },
					{ label: "Avoid predicting direction", hint: "Prefer relative-value opportunities" },
				],
			},
			{
				title: "How long should positions usually stay open?",
				hint: "This is a preference, not a hard filter.",
				options: [
					{ label: "Close the same day", hint: "Intraday" },
					{ label: "Hold for days", hint: "Multi-day" },
					{ label: "Hold for weeks", hint: "Multi-week" },
				],
			},
			{
				title: "Which experience is hardest to accept?",
				hint: "We use this to compare risk behavior.",
				options: [
					{ label: "Many small losses in a row", hint: "Loss streaks" },
					{ label: "Long periods without opportunities", hint: "Inactivity" },
					{ label: "An occasional sudden large loss", hint: "Tail loss" },
				],
			},
			{
				title: "If $100K fell temporarily, when might you stop?",
				hint: "Pick the closest point.",
				options: [
					{ label: "Around $95K", hint: "5% drawdown preference" },
					{ label: "Around $85K", hint: "15% drawdown preference" },
					{ label: "Around $80K", hint: "20% drawdown preference" },
				],
			},
			{
				title: "How may the strategy trade?",
				hint: "This sets required direction and leverage compatibility.",
				options: [
					{ label: "Long only, no leverage", hint: "Maximum 1×" },
					{ label: "Long and short, low leverage", hint: "Maximum 2×" },
					{ label: "Higher leverage", hint: "Maximum 5×" },
				],
			},
			{
				title: "How much capital will you allocate?",
				hint: "Used only for strategy capacity compatibility.",
				options: [
					{ label: "Up to $25K", hint: "$25,000 capacity required" },
					{ label: "$25K–$100K", hint: "$100,000 capacity required" },
					{ label: "Over $100K", hint: "$150,000 capacity required" },
				],
			},
			{
				title: "Which trading universe do you prefer?",
				hint: "Any means you do not restrict instruments.",
				options: [
					{ label: "Majors such as BTC and ETH", hint: "Major assets" },
					{ label: "Altcoins", hint: "Alternative assets" },
					{ label: "Any instruments", hint: "No universe restriction" },
				],
			},
		],
	},
	"zh-CN": {
		progress: "第 {{step}} 步，共 8 步",
		back: "返回",
		submit: "查找匹配策略",
		finding: "正在根据已发布证据匹配你的偏好…",
		results: "为你匹配的策略",
		resultIntro: "请比较全部三项。“最适合”是主推荐，另外两项分别展示相对更稳和更进取的选择。",
		retry: "修改答案",
		install: "安装精确版本",
		installed: "已安装",
		installing: "安装中…",
		disclaimer: "回测是历史研究，不代表未来表现，也不保证本金或收益。",
		limitedDifference: "当前策略库中三个选择的风险差异有限。",
		aiTitle: "偏好已整理，准备匹配策略",
		aiHint: "将根据你刚才的七项选择，对照已发布证据并返回三个不同的策略。",
		reviewTitle: "你的偏好",
		questions: [
			{
				title: "你希望策略主要怎样盈利？",
				hint: "选择偏好的大致方式。",
				options: [
					{ label: "顺着行情走", hint: "行情延续时参与" },
					{ label: "交易价格反转", hint: "寻找价格转折" },
					{ label: "尽量不猜方向", hint: "偏好相对价值机会" },
				],
			},
			{
				title: "你希望一笔交易通常持有多久？",
				hint: "这是偏好，不是硬过滤条件。",
				options: [
					{ label: "当天结束", hint: "日内" },
					{ label: "持有几天", hint: "多日" },
					{ label: "持有几周", hint: "多周" },
				],
			},
			{
				title: "哪种体验最难接受？",
				hint: "用于比较策略的风险行为。",
				options: [
					{ label: "连续很多次小亏", hint: "连续亏损" },
					{ label: "很久没有机会", hint: "长时间空窗" },
					{ label: "偶尔突然大亏", hint: "尾部损失" },
				],
			},
			{
				title: "投入 10 万美元，短期变成多少会考虑停止？",
				hint: "请选择最接近的一档。",
				options: [
					{ label: "9.5 万左右", hint: "5% 回撤偏好" },
					{ label: "8.5 万左右", hint: "15% 回撤偏好" },
					{ label: "8 万左右", hint: "20% 回撤偏好" },
				],
			},
			{
				title: "策略可以采用哪种交易方式？",
				hint: "用于方向和杠杆的硬兼容检查。",
				options: [
					{ label: "只做多、不加杠杆", hint: "最高 1 倍" },
					{ label: "多空、少量杠杆", hint: "最高 2 倍" },
					{ label: "较高杠杆", hint: "最高 5 倍" },
				],
			},
			{
				title: "你计划投入多少资金？",
				hint: "仅用于策略容量兼容检查。",
				options: [
					{ label: "2.5 万美元以内", hint: "按 2.5 万美元检查" },
					{ label: "2.5 万～10 万美元", hint: "按 10 万美元检查" },
					{ label: "10 万美元以上", hint: "按 15 万美元检查" },
				],
			},
			{
				title: "你偏好哪些交易品种？",
				hint: "“多个品种都可以”表示不限制品种。",
				options: [
					{ label: "BTC、ETH 等主流币", hint: "主流资产" },
					{ label: "山寨币", hint: "其他加密资产" },
					{ label: "多个品种都可以", hint: "不限制交易品种" },
				],
			},
		],
	},
	"zh-TW": {
		progress: "第 {{step}} 步，共 8 步",
		back: "返回",
		submit: "尋找配對策略",
		finding: "正在根據已發布證據配對你的偏好…",
		results: "為你配對的策略",
		resultIntro: "請比較全部三項。「最適合」是主要推薦，另外兩項分別顯示相對較穩和較積極的選擇。",
		retry: "修改答案",
		install: "安裝精確版本",
		installed: "已安裝",
		installing: "安裝中…",
		disclaimer: "回測是歷史研究，不代表未來表現，也不保證本金或收益。",
		limitedDifference: "目前策略庫中三個選擇的風險差異有限。",
		aiTitle: "偏好已整理，準備配對策略",
		aiHint: "將根據你剛才的七項選擇，對照已發布證據並傳回三個不同的策略。",
		reviewTitle: "你的偏好",
		questions: [
			{
				title: "你希望策略主要如何獲利？",
				hint: "選擇偏好的大致方式。",
				options: [
					{ label: "順著行情走", hint: "行情延續時參與" },
					{ label: "交易價格反轉", hint: "尋找價格轉折" },
					{ label: "儘量不猜方向", hint: "偏好相對價值機會" },
				],
			},
			{
				title: "你希望一筆交易通常持有多久？",
				hint: "這是偏好，不是硬性篩選。",
				options: [
					{ label: "當天結束", hint: "日內" },
					{ label: "持有幾天", hint: "多日" },
					{ label: "持有幾週", hint: "多週" },
				],
			},
			{
				title: "哪種體驗最難接受？",
				hint: "用於比較策略的風險行為。",
				options: [
					{ label: "連續很多次小虧", hint: "連續虧損" },
					{ label: "很久沒有機會", hint: "長時間空窗" },
					{ label: "偶爾突然大虧", hint: "尾部損失" },
				],
			},
			{
				title: "投入 10 萬美元，短期變成多少會考慮停止？",
				hint: "請選擇最接近的一檔。",
				options: [
					{ label: "9.5 萬左右", hint: "5% 回撤偏好" },
					{ label: "8.5 萬左右", hint: "15% 回撤偏好" },
					{ label: "8 萬左右", hint: "20% 回撤偏好" },
				],
			},
			{
				title: "策略可以採用哪種交易方式？",
				hint: "用於方向和槓桿的硬相容檢查。",
				options: [
					{ label: "只做多、不加槓桿", hint: "最高 1 倍" },
					{ label: "多空、少量槓桿", hint: "最高 2 倍" },
					{ label: "較高槓桿", hint: "最高 5 倍" },
				],
			},
			{
				title: "你計畫投入多少資金？",
				hint: "僅用於策略容量相容檢查。",
				options: [
					{ label: "2.5 萬美元以內", hint: "按 2.5 萬美元檢查" },
					{ label: "2.5 萬～10 萬美元", hint: "按 10 萬美元檢查" },
					{ label: "10 萬美元以上", hint: "按 15 萬美元檢查" },
				],
			},
			{
				title: "你偏好哪些交易品種？",
				hint: "「多個品種都可以」表示不限制品種。",
				options: [
					{ label: "BTC、ETH 等主流幣", hint: "主流資產" },
					{ label: "山寨幣", hint: "其他加密資產" },
					{ label: "多個品種都可以", hint: "不限制交易品種" },
				],
			},
		],
	},
	ko: {
		progress: "8단계 중 {{step}}단계",
		back: "뒤로",
		submit: "맞는 전략 찾기",
		finding: "게시된 근거와 선호도를 비교하는 중…",
		results: "추천 전략",
		resultIntro:
			"세 항목을 모두 비교하세요. 가장 적합한 전략이 주 추천이며, 나머지는 더 안정적인 선택과 더 공격적인 선택입니다.",
		retry: "답변 변경",
		install: "정확한 버전 설치",
		installed: "설치됨",
		installing: "설치 중…",
		disclaimer: "백테스트는 과거 연구이며 미래 성과나 원금·수익을 보장하지 않습니다.",
		limitedDifference: "현재 카탈로그의 세 선택은 위험 차이가 제한적입니다.",
		aiTitle: "선호도 정리가 완료되었습니다",
		aiHint: "선택한 일곱 가지 조건을 게시된 근거와 비교해 서로 다른 전략 세 개를 제안합니다.",
		reviewTitle: "선택한 선호도",
		questions: [
			{
				title: "어떤 방식으로 수익을 추구하길 원하나요?",
				hint: "선호하는 전반적 방식을 고르세요.",
				options: [
					{ label: "추세 따르기", hint: "움직임이 이어질 때 참여" },
					{ label: "가격 반전 거래", hint: "가격 전환 탐색" },
					{ label: "방향 예측 최소화", hint: "상대가치 기회 선호" },
				],
			},
			{
				title: "포지션을 보통 얼마나 유지할까요?",
				hint: "선호도이며 하드 필터가 아닙니다.",
				options: [
					{ label: "당일 종료", hint: "인트라데이" },
					{ label: "며칠 보유", hint: "수일" },
					{ label: "몇 주 보유", hint: "수주" },
				],
			},
			{
				title: "가장 견디기 어려운 경험은 무엇인가요?",
				hint: "위험 행동을 비교하는 데 사용합니다.",
				options: [
					{ label: "연속된 여러 번의 소액 손실", hint: "연속 손실" },
					{ label: "오랫동안 기회가 없음", hint: "비활성 기간" },
					{ label: "가끔 발생하는 갑작스러운 큰 손실", hint: "꼬리 손실" },
				],
			},
			{
				title: "$100K가 단기간에 얼마가 되면 중단을 고려하나요?",
				hint: "가장 가까운 수준을 고르세요.",
				options: [
					{ label: "약 $95K", hint: "5% 낙폭 선호" },
					{ label: "약 $85K", hint: "15% 낙폭 선호" },
					{ label: "약 $80K", hint: "20% 낙폭 선호" },
				],
			},
			{
				title: "어떤 거래 방식을 허용하나요?",
				hint: "방향과 레버리지 호환성을 확인합니다.",
				options: [
					{ label: "롱 전용, 무레버리지", hint: "최대 1배" },
					{ label: "롱·숏, 낮은 레버리지", hint: "최대 2배" },
					{ label: "높은 레버리지", hint: "최대 5배" },
				],
			},
			{
				title: "얼마를 배정할 계획인가요?",
				hint: "전략 용량 호환성에만 사용합니다.",
				options: [
					{ label: "$25K 이하", hint: "$25,000 기준" },
					{ label: "$25K–$100K", hint: "$100,000 기준" },
					{ label: "$100K 초과", hint: "$150,000 기준" },
				],
			},
			{
				title: "어떤 거래 대상을 선호하나요?",
				hint: "모두 가능은 거래 대상을 제한하지 않는다는 뜻입니다.",
				options: [
					{ label: "BTC·ETH 등 주요 자산", hint: "주요 자산" },
					{ label: "알트코인", hint: "기타 암호자산" },
					{ label: "모든 거래 대상", hint: "제한 없음" },
				],
			},
		],
	},
}
