/* global Zotero, Services, Components, ChromeUtils */
var chromeHandle, PaperAuto;
const PREFIX = "extensions.zotero.paper-auto.";
const REALM = "Paper AutoTranslate Backend";
const DEFAULT_BACKEND = "";
const DEFAULT_PREFETCH = null;

function install() {}
function uninstall() {}

async function startup({ rootURI, resourceURI }) {
  await Zotero.initializationPromise;
  await Zotero.uiReadyPromise;
  rootURI = rootURI || resourceURI.spec;
  const aom = Components.classes["@mozilla.org/addons/addon-manager-startup;1"]
    .getService(Components.interfaces.amIAddonManagerStartup);
  chromeHandle = aom.registerChrome(
    Services.io.newURI(rootURI + "manifest.json"),
    [["content", "paper-auto", rootURI]]
  );
  const { setInterval, clearInterval } = ChromeUtils.importESModule("resource://gre/modules/Timer.sys.mjs");
  if (DEFAULT_PREFETCH && !Services.prefs.prefHasUserValue(PREFIX + "prefetch.enabled")) {
    for (const [key, value] of Object.entries(DEFAULT_PREFETCH)) {
      Zotero.Prefs.set(PREFIX + "prefetch." + key, key === "minFreeBytes" ? String(value) : value, true);
    }
    Services.prefs.savePrefFile(null);
  }
  const prefetchScope = { Zotero, Components };
  Services.scriptloader.loadSubScript(rootURI + "prefetch.js", prefetchScope);
  const v5Scope = { Zotero, Services, Components };
  Services.scriptloader.loadSubScript(rootURI + "queue.js", v5Scope);

  PaperAuto = {
    paperAutoV5: new v5Scope.PaperAutoV5(null),
    prefetch: new prefetchScope.TranslationPrefetch(),
    timer: null,
    observer: null,
    windows: new Set(),
    busy: false,

    async token() {
      const entries = await Services.logins.searchLoginsAsync({ origin: "chrome://zotero", httpRealm: REALM });
      return entries[0]?.password || "";
    },

    async call(path, data, options = {}) {
      const url = Zotero.Prefs.get(PREFIX + "url", true);
      if (!/^https:\/\/[a-z0-9.-]+\.ts\.net(?::\d+)?$/.test(url || "")) {
        throw new Error("请先配置 Tailscale 后台地址");
      }
      const token = await this.token();
      if (!token) throw new Error("请先配置后台访问密钥");
      const response = await Zotero.HTTP.request(data === undefined ? "GET" : "POST", url + path, {
        headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
        body: data === undefined ? undefined : JSON.stringify(data),
        responseType: options.responseType || "json",
        timeout: 20000,
        errorDelayMax: 0
      });
      return options.responseType === "arraybuffer" ? response.responseBuffer : response.response;
    },

    pending() {
      return JSON.parse(Zotero.Prefs.get(PREFIX + "outbox", true) || "[]");
    },

    async add(keys) {
      const all = [...new Set([...this.pending(), ...keys])];
      Zotero.Prefs.set(PREFIX + "outbox", JSON.stringify(all), true);
      Services.prefs.savePrefFile(null);
      await this.flush();
    },

    async flush() {
      if (this.busy) return;
      this.busy = true;
      try {
        while (this.pending().length) {
          const batch = this.pending().slice(0, 100);
          await this.call("/enqueue", { keys: batch });
          Zotero.Prefs.set(PREFIX + "outbox", JSON.stringify(this.pending().filter(k => !batch.includes(k))), true);
          Services.prefs.savePrefFile(null);
        }
        Zotero.Prefs.set(PREFIX + "lastError", "", true);
      } catch (error) {
        Zotero.Prefs.set(PREFIX + "lastError", error.message, true);
      } finally {
        this.busy = false;
      }
    },

    original(item) {
      return item?.isAttachment() && item.libraryID === Zotero.Libraries.userLibraryID &&
        item.attachmentContentType === "application/pdf" && !item.deleted &&
        !item.getTags().some(t => t.tag.startsWith("paper-auto:")) &&
        !/(?:[._-](?:mono|dual)(?:[._-]|$)|no_watermark)/i.test(item.attachmentFilename || "");
    },

    async sourceKeys(items) {
      const keys = [];
      for (const item of items) {
        const children = item.isRegularItem() ? await Zotero.Items.getAsync(item.getAttachments()) : [item];
        for (const child of children) if (this.original(child)) keys.push(child.key);
      }
      if (!keys.length) throw new Error("未找到原文 PDF 附件");
      return [...new Set(keys)];
    },

    async translate(items) {
      for (const source of await this.sourceKeys(items)) {
        await this.paperAutoV5.create("translate", source, {
          engine: "paperlocale",
          modelPolicy: "primary",
          outputs: ["mono", "dual"]
        });
      }
      this.panel();
    },

    async forceRetranslate(items) {
      for (const source of await this.sourceKeys(items)) {
        await this.paperAutoV5.create("translate", source, {
          engine: "paperlocale",
          modelPolicy: "primary",
          outputs: ["mono", "dual"],
          force: true
        });
      }
      this.panel();
    },

    async preview(items) {
      for (const source of await this.sourceKeys(items)) {
        await this.paperAutoV5.create("preview", source, { modelPolicy: "preview" });
      }
      this.panel();
    },

    panel() {
      const existing = Services.wm.getMostRecentWindow("paper-auto-queue");
      if (existing && !existing.closed) {
        existing.focus();
        return;
      }
      const win = Zotero.getMainWindow();
      win.openDialog(
        "chrome://paper-auto/content/queue.xhtml",
        "paper-auto-queue",
        "chrome,centerscreen,resizable,width=1120,height=720",
        this
      );
    },

    async configure() {
      const win = Zotero.getMainWindow();
      const address = { value: Zotero.Prefs.get(PREFIX + "url", true) || DEFAULT_BACKEND };
      if (!Services.prompt.prompt(win, "Paper AutoTranslate", "Tailscale HTTPS 后台地址", address, null, {})) return;
      if (!/^https:\/\/[a-z0-9.-]+\.ts\.net(?::\d+)?$/.test(address.value)) {
        throw new Error("地址需为 Tailscale HTTPS 域名");
      }
      const key = { value: "" };
      if (!Services.prompt.promptPassword(win, "Paper AutoTranslate", "后台访问密钥", key, null, {})) return;
      const previous = await Services.logins.searchLoginsAsync({ origin: "chrome://zotero", httpRealm: REALM });
      for (const login of previous) Services.logins.removeLogin(login);
      const login = Components.classes["@mozilla.org/login-manager/loginInfo;1"]
        .createInstance(Components.interfaces.nsILoginInfo);
      login.init("chrome://zotero", null, REALM, "paper-auto", key.value, "", "");
      await Services.logins.addLoginAsync(login);
      Zotero.Prefs.set(PREFIX + "url", address.value, true);
      await this.call("/status");
      await this.flush();
      this.panel();
    },

    _makeItem(win, id, label, action) {
      const node = win.document.createXULElement("menuitem");
      node.id = id;
      node.setAttribute("label", label);
      node.addEventListener("command", () =>
        Promise.resolve().then(action).catch(error => Services.prompt.alert(win, "Paper AutoTranslate", error.message))
      );
      return node;
    },

    contextMenu(win) {
      const popup = win.document.getElementById("zotero-itemmenu");
      if (!popup || popup.querySelector("#paper-auto-context")) return;
      const menu = win.document.createXULElement("menu");
      menu.id = "paper-auto-context";
      menu.setAttribute("label", "Paper AutoTranslate");
      const sub = win.document.createXULElement("menupopup");
      sub.append(
        this._makeItem(win, "paper-auto-ctx-translate", "翻译论文（单语 + 双语）", () => this.translate(win.ZoteroPane.getSelectedItems())),
        this._makeItem(win, "paper-auto-ctx-retranslate", "强制重译（1.8 OCR + 主模型）", () => this.forceRetranslate(win.ZoteroPane.getSelectedItems())),
        this._makeItem(win, "paper-auto-ctx-preview", "仅预览（不发布）", () => this.preview(win.ZoteroPane.getSelectedItems())),
        this._makeItem(win, "paper-auto-ctx-queue", "打开翻译队列", () => this.panel())
      );
      menu.append(sub);
      popup.append(menu);
    },

    menu(win) {
      if (win.document.getElementById("paper-auto-tools")) return;
      const menu = win.document.createXULElement("menu");
      menu.id = "paper-auto-tools";
      menu.setAttribute("label", "后台论文翻译");
      const popup = win.document.createXULElement("menupopup");
      popup.append(
        this._makeItem(win, "paper-auto-tools-queue", "打开翻译队列", () => this.panel()),
        this._makeItem(win, "paper-auto-tools-translate", "翻译选中论文", () => this.translate(win.ZoteroPane.getSelectedItems())),
        this._makeItem(win, "paper-auto-tools-retranslate", "强制重译选中论文（1.8 + 主模型）", () => this.forceRetranslate(win.ZoteroPane.getSelectedItems())),
        this._makeItem(win, "paper-auto-tools-collection", "将当前分类加入队列", async () => {
          const collection = win.ZoteroPane.getSelectedCollection();
          if (!collection) throw new Error("请先选择一个分类");
          const items = collection.getChildItems();
          if (Services.prompt.confirm(win, "批量翻译", "将当前分类的原文 PDF 加入后台队列？已完成任务会自动跳过。")) {
            await this.add(await this.sourceKeys(items));
            this.panel();
          }
        }),
        this._makeItem(win, "paper-auto-tools-config", "配置后台连接", () => this.configure())
      );
      menu.append(popup);
      win.document.getElementById("menu_ToolsPopup").append(menu);
      this.contextMenu(win);
      this.windows.add(win);
    },

    stop() {
      this.prefetch.stop();
      clearInterval(this.timer);
      if (this.observer) Zotero.Notifier.unregisterObserver(this.observer);
      for (const win of this.windows) {
        win.document.getElementById("paper-auto-tools")?.remove();
        win.document.getElementById("paper-auto-context")?.remove();
      }
      for (const win of Services.wm.getEnumerator(null)) {
        if (win.location?.href === "chrome://paper-auto/content/queue.xhtml") win.close();
      }
    }
  };

  PaperAuto.paperAutoV5.api = PaperAuto;
  Zotero.paperAuto = PaperAuto;
  PaperAuto.observer = Zotero.Notifier.registerObserver({
    async notify(event, type, ids) {
      if (event !== "add" || type !== "item") return;
      const items = await Zotero.Items.getAsync(ids);
      PaperAuto.prefetch.enqueue(items);
      const keys = items.filter(item => PaperAuto.original(item)).map(item => item.key);
      if (keys.length) await PaperAuto.add(keys);
    }
  }, ["item"], "paper-auto");

  for (const win of Zotero.getMainWindows()) PaperAuto.menu(win);
  PaperAuto.timer = setInterval(() => PaperAuto.flush(), 60000);
  PaperAuto.prefetch.recent();
  await PaperAuto.flush();
}

function onMainWindowLoad({ window }) { PaperAuto?.menu(window); }
function onMainWindowUnload({ window }) { PaperAuto?.windows.delete(window); }
function shutdown(data, reason) {
  if (reason === APP_SHUTDOWN) return;
  PaperAuto?.stop();
  delete Zotero.paperAuto;
  chromeHandle?.destruct();
}
