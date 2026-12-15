const SERVER_KEY = "stockeServerURL";
const TOKEN_KEY = "stockeWidgetToken";

async function configureIfNeeded() {
  if (config.runsInWidget) return;

  let serverURL = Keychain.contains(SERVER_KEY)
    ? await Keychain.get(SERVER_KEY)
    : "";
  let token = Keychain.contains(TOKEN_KEY)
    ? await Keychain.get(TOKEN_KEY)
    : "";

  const alert = new Alert();
  alert.title = "Stocke 위젯 설정";
  alert.message = "서버 주소와 위젯 전용 토큰을 입력하세요.";
  alert.addTextField("https://hyungdon.store", serverURL);
  alert.addSecureTextField("STOCKE_WIDGET_TOKEN", token);
  alert.addAction("저장");
  alert.addCancelAction("취소");

  await alert.presentAlert();

  serverURL = alert.textFieldValue(0).trim();
  token = alert.textFieldValue(1).trim();
  if (!serverURL || !token) return;

  await Keychain.set(SERVER_KEY, serverURL.replace(/\/+$/, ""));
  await Keychain.set(TOKEN_KEY, token);
  return true;
}

function signedWon(value) {
  const amount = Number(value) || 0;
  const sign = amount > 0 ? "+" : "";
  return `${sign}${amount.toLocaleString("ko-KR")}원`;
}

function addText(widget, text, font, color = null, lineLimit = 1) {
  const item = widget.addText(text);
  item.font = font;
  item.lineLimit = lineLimit;
  if (color) item.textColor = color;
  return item;
}

async function createWidget() {
  const serverURL = Keychain.contains(SERVER_KEY)
    ? await Keychain.get(SERVER_KEY)
    : "";
  const token = Keychain.contains(TOKEN_KEY)
    ? await Keychain.get(TOKEN_KEY)
    : "";

  const widget = new ListWidget();
  widget.backgroundColor = new Color("#131720");
  widget.setPadding(12, 12, 12, 12);
  widget.refreshAfterDate = new Date(Date.now() + 15 * 60 * 1000);

  if (!serverURL || !token) {
    addText(widget, "Stocke 설정 필요", Font.boldSystemFont(16));
    addText(widget, "앱에서 스크립트를 한 번 실행하세요.", Font.systemFont(10), new Color("#aab3c2"));
  } else {
    try {
      const requestURL = `${serverURL.replace(/\/+$/, "")}/api/widget-summary?_=${Date.now()}`;
      const request = new Request(requestURL);
      request.headers = {
        Accept: "application/json",
        Authorization: `Bearer ${token}`,
      };

      const summary = await request.loadJSON();
      const signals = Array.isArray(summary.daily_williams_signals)
        ? summary.daily_williams_signals.slice(0, 10)
        : [];

      addText(widget, "일봉 윈리엄 매수신호",
        Font.boldSystemFont(14), new Color("#38bdf8"));
      widget.addSpacer(4);

      if (config.widgetFamily === "medium") {
        if (!signals.length) {
          addText(widget, "대상 종목 없음",
            Font.boldSystemFont(12), new Color("#aab3c2"));
        } else {
          const columns = [[], []];
          signals.forEach((item, index) => {
            columns[index % 2].push(item.stock_name || item.stock_code);
          });

          const row = widget.addStack();
          row.layoutHorizontally();
          row.addSpacer();

          [columns[0], columns[1]].forEach((names, columnIndex) => {
            const column = row.addStack();
            column.layoutVertically();
            names.forEach((name) => {
              addText(column, name, Font.systemFont(11), new Color("#e8edf5"));
            });
            if (columnIndex === 0) row.addSpacer(28);
          });

          row.addSpacer();
        }
      } else {
        const smallSignals = signals.slice(0, 3);
        if (!smallSignals.length) {
          addText(widget, "대상 종목 없음",
            Font.boldSystemFont(12), new Color("#aab3c2"));
        } else {
          smallSignals.forEach((item) => {
            addText(widget, item.stock_name || item.stock_code,
              Font.systemFont(12), new Color("#e8edf5"));
          });
        }
      }
    } catch (error) {
      addText(widget, "Stocke", Font.boldSystemFont(16));
      addText(widget, "정보를 불러오지 못했습니다.", Font.systemFont(11), new Color("#f87171"));
      addText(widget, String(error), Font.systemFont(10), new Color("#aab3c2"), 2);
    }
  }

  widget.url = `${serverURL || "https://hyungdon.store"}/dashboard`;
  return widget;
}

const configured = await configureIfNeeded();
if (configured === false) throw new Error("설정이 취소되었습니다.");

const widget = await createWidget();

if (config.runsInWidget) {
  Script.setWidget(widget);
} else if (config.widgetFamily === "medium") {
  await widget.presentMedium();
} else {
  await widget.presentSmall();
}

Script.complete();
