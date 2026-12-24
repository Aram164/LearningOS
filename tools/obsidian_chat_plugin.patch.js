  get learningOSChat() { return this.binaryName.split("/").pop() === "codex_obsidian.py"; }
// @spawn
    if (this.learningOSChat) {
      const context = opts.context;
      const request = {
        protocol: "learningos-chat/1",
        chat_id: opts.cliSessionId,
        resume: opts.resumeSession === true,
        nonce: require("crypto").randomBytes(32).toString("base64url"),
        user_message: opts.prompt,
        context: {
          vault_path: context.vaultPath,
          active_file_path: context.activeFilePath ?? null,
          active_file_text: context.activeFileContent ?? null,
          selection: context.selection ?? null, cursor: context.cursorPosition ?? null, open_view: context.openView ?? null
        },
        plugin: { version: "1.5.3", patch: "learningos-chat-patch/1" }
      };
      return {
        learningOSStatusOnly: opts.prompt.normalize("NFKC").trim().toLowerCase().replace(/[.!]$/, "") === "/status",
        learningOSDiagnostic: (text) => /(?:^|\n)LearningOS: [^\n]+\n?$/.test(text),
        command: this.binaryName, args: ["--protocol", "learningos-chat/1"],
        stdinData: JSON.stringify(request) + "\n"
      };
    }
// @stream
    if (this.learningOSChat) {
      const { StringDecoder } = require("string_decoder");
      const decoder = new StringDecoder("utf8");
      for await (const chunk of stdout) {
        const content = decoder.write(chunk);
        if (content) yield { role: "assistant", content, timestamp: Date.now() };
      }
      const tail = decoder.end();
      if (tail) yield { role: "assistant", content: tail, timestamp: Date.now() };
      return;
    }
// @images
    if (this.adapter.learningOSChat && this.pendingImages.length) {
      this.showError("LearningOS chat accepts text only. Remove the image and paste its text or select a note.");
      return;
    }
// @stop
    if (this.adapter.learningOSChat) {
      const session = this.sessionManager.getSession(this.sessionId);
      if (session?.process) this.sessionManager.stopSession(this.sessionId);
      else if (session) session.learningOSCancelled = true;
      return;
    }
// @view
    if (this.adapter.learningOSChat) { const view = this.app.workspace.getMostRecentLeaf()?.view, state = view?.getState?.() ?? {}, type = view?.getViewType?.() ?? null, text = (value) => typeof value === "string" ? value : null; context.openView = type && type !== CHAT_VIEW_TYPE ? { type, unit: text(state.unitId), stage: text(state.stageId), concept: text(state.concept) } : null; }
