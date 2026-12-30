/* global Zotero, Components */
var TranslationPrefetch = class {
  constructor() {
    this.prefix = "extensions.zotero.paper-auto.prefetch.";
    this.pending = new Set();
    this.running = null;
    this.stopped = false;
    this.error = "";
  }
  enabled() { return Zotero.Prefs.get(this.prefix + "enabled", false) === true; }
  translated(item) {
    return item?.isAttachment() && item.libraryID === Zotero.Libraries.userLibraryID &&
      item.attachmentContentType === "application/pdf" && !item.deleted &&
      item.getTags().some(tag => tag.tag.startsWith("paper-auto:"));
  }
  report(error) {
    this.error = error.message;
    Zotero.logError(error);
  }
  async recent() {
    if (!this.enabled()) return;
    try {
      const limit = Zotero.Prefs.get(this.prefix + "recentLimit", true);
      if (!Number.isInteger(limit) || limit < 1) throw new Error("Missing translation prefetch recentLimit");
      const ids = await Zotero.DB.columnQueryAsync(
        "SELECT DISTINCT i.itemID FROM items i JOIN itemAttachments a USING(itemID) JOIN itemTags it USING(itemID) JOIN tags t USING(tagID) WHERE i.libraryID=? AND t.name LIKE ? AND a.contentType=? AND i.itemID NOT IN (SELECT itemID FROM deletedItems) ORDER BY i.dateAdded DESC LIMIT ?",
        [Zotero.Libraries.userLibraryID, "paper-auto:%", "application/pdf", limit]);
      await this.enqueue(await Zotero.Items.getAsync(ids));
    } catch (error) { this.report(error); }
  }
  enqueue(items) {
    if (!this.enabled() || this.stopped) return Promise.resolve();
    for (const item of items) if (this.translated(item)) this.pending.add(item.id);
    if (!this.running) this.running = this.drain().finally(() => {
      this.running = null;
      if (this.pending.size && !this.stopped && this.enabled()) this.enqueue([]);
    });
    return this.running;
  }
  async drain() {
    try {
      const minimum = Number(Zotero.Prefs.get(this.prefix + "minFreeBytes", true));
      if (!Number.isInteger(minimum) || minimum < 1) throw new Error("Missing translation prefetch minFreeBytes");
      const directory = Components.classes["@mozilla.org/file/local;1"].createInstance(Components.interfaces.nsIFile);
      directory.initWithPath(Zotero.DataDirectory.dir);
      while (this.pending.size && !this.stopped && this.enabled()) {
        const id = this.pending.values().next().value;
        const item = await Zotero.Items.getAsync(id);
        if (this.translated(item) && !(await item.fileExists())) {
          if (this.stopped || !this.enabled()) break;
          if (directory.diskSpaceAvailable < minimum) throw new Error("译文提前下载已暂停：磁盘可用空间不足 " + (minimum / 1024 ** 3).toFixed(1) + " GiB");
          await Zotero.Sync.Runner.downloadFile(item);
          if (!(await item.fileExists())) throw new Error("译文提前下载未完成，请检查 Zotero 文件同步状态");
        }
        this.pending.delete(id);
      }
      this.error = "";
    } catch (error) {
      this.pending.clear();
      this.report(error);
    }
  }
  stop() { this.stopped = true; this.pending.clear(); }
};
