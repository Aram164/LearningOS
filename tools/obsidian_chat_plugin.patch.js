    if (["codex_obsidian.py", "claude_obsidian.py", "gemini_obsidian.py", "learningos_chat.py"].includes(this.binaryName.split("/").pop() || "")) {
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
          selection: context.selection ?? null,
          cursor: context.cursorPosition ?? null
        },
        plugin: { version: "1.5.3", patch: "learningos-chat-patch/1" }
      };
      return { command: this.binaryName, args: ["--protocol", "learningos-chat/1"],
        stdinData: JSON.stringify(request) + "\n" };
    }
