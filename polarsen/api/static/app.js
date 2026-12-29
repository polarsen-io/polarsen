const TEXT = {
  fr: {
    loading: "Connexion…",
    hello: (name) => `Bonjour ${name}.`,
    openFromBot: "Ouvrez cette page depuis le bouton du bot.",
    expired: "Cette page est restée ouverte trop longtemps. Fermez-la, puis rouvrez-la depuis le bot.",
    notInvited: "Polarsen n'est pas encore ouvert à votre compte ici. Le bot continue de fonctionner.",
    failed: "La connexion n'a pas abouti. Réessayez dans un moment.",
    groups: "Vos groupes",
    unnamed: "Groupe sans nom",
    selected: "Choisi dans le bot",
    messages: ["message", "messages"],
    discussions: ["discussion", "discussions"],
    lastMessage: (date) => `Dernier message le ${date}`,
    noGroup: "Aucun groupe pour l'instant. Envoyez /add_chat au bot pour en ajouter un.",
    noneSelected: "Pour poser une question, choisissez un groupe : envoyez /select_chats au bot.",
    ask: "Revenir au bot et poser une question",
    state: {
      ready: "Prêt",
      indexing: "Indexation en cours",
      needs_ai_key: "En attente de votre clé IA (/select_ai)",
      failed: "Échec de l'indexation, écrivez à hello@polarsen.io",
    },
  },
  en: {
    loading: "Signing in…",
    hello: (name) => `Hello ${name}.`,
    openFromBot: "Open this page from the bot's button.",
    expired: "This page stayed open too long. Close it, then open it again from the bot.",
    notInvited: "Polarsen isn't open to your account here yet. The bot still works.",
    failed: "Signing in didn't work. Try again in a moment.",
    groups: "Your groups",
    unnamed: "Unnamed group",
    selected: "Selected in the bot",
    messages: ["message", "messages"],
    discussions: ["discussion", "discussions"],
    lastMessage: (date) => `Last message on ${date}`,
    noGroup: "No groups yet. Send /add_chat to the bot to add one.",
    noneSelected: "To ask a question, select a group first: send /select_chats to the bot.",
    ask: "Go back to the bot and ask a question",
    state: {
      ready: "Ready",
      indexing: "Being indexed",
      needs_ai_key: "Waiting for your AI key (/select_ai)",
      failed: "Indexing failed, write to hello@polarsen.io",
    },
  },
};

const byId = (id) => document.getElementById(id);
const telegram = window.Telegram?.WebApp;
const lang = (telegram?.initDataUnsafe?.user?.language_code ?? navigator.language).startsWith("fr") ? "fr" : "en";
const t = TEXT[lang];

// Group names come from other people's exports: always set as text, never as HTML
function element(tag, className, ...children) {
  const node = document.createElement(tag);
  node.className = className;
  node.append(...children);
  return node;
}

function count(n, [one, many]) {
  return `${n.toLocaleString(lang)} ${n === 1 || (n === 0 && lang === "fr") ? one : many}`;
}

function groupCard(chat) {
  const lines = [`${count(chat.message_count, t.messages)} · ${count(chat.discussion_count, t.discussions)}`];
  if (chat.cutoff_date) {
    const date = new Date(chat.cutoff_date).toLocaleDateString(lang, { dateStyle: "long", timeZone: "UTC" });
    lines.push(t.lastMessage(date));
  }
  const badges = element("span", "badges", element("span", `badge ${chat.state}`, t.state[chat.state]));
  if (chat.is_selected) badges.append(element("span", "badge", t.selected));
  return element(
    "li",
    chat.is_selected ? "group selected" : "group",
    element("strong", "", chat.name || t.unnamed),
    ...lines.map((line) => element("span", "muted", line)),
    badges,
  );
}

function showGroups(chats) {
  const selected = chats.find((chat) => chat.is_selected);
  const canSelect = !selected && chats.some((chat) => chat.state === "ready");
  byId("groups-title").textContent = t.groups;
  byId("group-list").replaceChildren(...chats.map(groupCard));
  byId("hint").textContent = chats.length === 0 ? t.noGroup : canSelect ? t.noneSelected : "";
  byId("ask").textContent = t.ask;
  byId("ask").hidden = selected?.state !== "ready";
  byId("ask").addEventListener("click", () => telegram.close());
  byId("groups").hidden = false;
}

async function signIn() {
  // Undefined when the browser refused Telegram's script
  if (!telegram) return t.failed;
  if (!telegram.initData) return t.openFromBot;
  telegram.ready();
  telegram.expand();
  const response = await fetch("/v1/telegram/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ init_data: telegram.initData }),
  });
  if (!response.ok) return { 401: t.expired, 403: t.notInvited }[response.status] ?? t.failed;
  const session = await response.json();
  showGroups(session.chats);
  return t.hello(session.first_name);
}

document.documentElement.lang = lang;
byId("status").textContent = t.loading;
byId("status").textContent = await signIn().catch(() => t.failed);
