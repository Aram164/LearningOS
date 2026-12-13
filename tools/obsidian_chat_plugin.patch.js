    if ((this.binaryName.split("/").pop() || "") === "codex_obsidian.py") {
      const fs = require("fs"), path = require("path");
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
      const repoRoot = path.isAbsolute(this.binaryName)
        ? path.dirname(path.dirname(path.resolve(this.binaryName)))
        : context.vaultPath;
      const venvPy = repoRoot ? path.join(repoRoot, ".venv", "bin", "python") : "";
      let hasVenv = false;
      if (venvPy) {
        try {
          hasVenv = fs.statSync(venvPy).isFile();
          if (hasVenv) fs.accessSync(venvPy, fs.constants.X_OK);
        } catch (_) { hasVenv = false; }
      }
      return {
        command: hasVenv ? venvPy : this.binaryName,
        args: hasVenv ? [this.binaryName, "--protocol", "learningos-chat/1"] : ["--protocol", "learningos-chat/1"],
        stdinData: JSON.stringify(request) + "\n"
      };
    }
