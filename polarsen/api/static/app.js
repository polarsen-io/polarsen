const TEXT = {
  fr: {
    loading: "Connexion…",
    hello: (name) => `Bonjour ${name}. Telegram a confirmé votre identité.`,
    openFromBot: "Ouvrez cette page depuis le bouton du bot.",
    expired: "Cette page est restée ouverte trop longtemps. Fermez-la, puis rouvrez-la depuis le bot.",
    notInvited: "Polarsen n'est pas encore ouvert à votre compte ici. Le bot continue de fonctionner.",
    failed: "La connexion n'a pas abouti. Réessayez dans un moment.",
    file: "Essai : choisissez un fichier JSON. Il est lu sur cet appareil et n'est pas envoyé.",
    reading: "Lecture…",
    read: (size) => `Fichier lu en entier : ${size} Mo.`,
    unreadable: "Ce fichier n'a pas pu être lu.",
  },
  en: {
    loading: "Signing in…",
    hello: (name) => `Hello ${name}. Telegram confirmed who you are.`,
    openFromBot: "Open this page from the bot's button.",
    expired: "This page stayed open too long. Close it, then open it again from the bot.",
    notInvited: "Polarsen isn't open to your account here yet. The bot still works.",
    failed: "Signing in didn't work. Try again in a moment.",
    file: "Trial: choose a JSON file. It is read on this device and isn't sent.",
    reading: "Reading…",
    read: (size) => `File read in full: ${size} MB.`,
    unreadable: "This file couldn't be read.",
  },
};

const byId = (id) => document.getElementById(id);
const telegram = window.Telegram?.WebApp;
const lang = (telegram?.initDataUnsafe?.user?.language_code ?? navigator.language).startsWith("fr") ? "fr" : "en";
const t = TEXT[lang];

async function signIn() {
  // Undefined when the browser refused Telegram's script
  if (!telegram) return t.failed;
  if (!telegram.initData) return t.openFromBot;
  telegram.ready();
  telegram.expand();
  byId("device").textContent = `Telegram ${telegram.platform} · ${telegram.version}`;
  const response = await fetch("/v1/telegram/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ init_data: telegram.initData }),
  });
  if (!response.ok) return { 401: t.expired, 403: t.notInvited }[response.status] ?? t.failed;
  byId("trial").hidden = false;
  return t.hello((await response.json()).first_name);
}

async function readFile(file) {
  const { byteLength } = await file.arrayBuffer();
  const size = byteLength / 1024 / 1024;
  return t.read(size.toLocaleString(lang, { maximumFractionDigits: 1 }));
}

document.documentElement.lang = lang;
byId("file-label").textContent = t.file;
byId("status").textContent = t.loading;
byId("status").textContent = await signIn().catch(() => t.failed);

byId("file").addEventListener("change", async ({ target }) => {
  const [file] = target.files;
  if (!file) return;
  byId("file-result").textContent = t.reading;
  byId("file-result").textContent = await readFile(file).catch(() => t.unreadable);
});
