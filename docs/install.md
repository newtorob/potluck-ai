# Getting started with Potluck

Potluck is local-first AI. It runs open-source models on your own machine, and it can join your own machines into one private encrypted pool so you can run bigger models and share the load across hardware you own. Your prompts stay on your own machines.

This guide takes you from zero to running, then shows how to connect your own machines together.

- [1. Install the app](#1-install-the-app)
- [2. First run: pick a model and choose local access](#2-first-run-pick-a-model-and-choose-local-access)
- [3. Use it](#3-use-it)
- [4. Add your own machines (LAN or household mesh)](#4-add-your-own-machines-lan-or-household-mesh)
- [Troubleshooting](#troubleshooting)

> Potluck is early software. Download the installer for your platform at [trypotluck.ai](https://trypotluck.ai).

---

## 1. Install the app

One installer gives you everything: the local model runtime, the chat app, the OpenAI/Anthropic gateway for coding tools, and the mesh that connects your machines. There is no step two where you install something else.

### macOS

1. Download the `.dmg` from [trypotluck.ai](https://trypotluck.ai) (`Potluck AI-<version>-arm64.dmg`, for Apple Silicon).
2. Double-click it and drag **Potluck AI** into your Applications folder.
3. Open it from Applications. The first launch unpacks a couple of bundled pieces, so give it 10 to 20 seconds.

The public build is signed and notarized, so macOS opens it normally. If you see "unidentified developer," download the current build from [trypotluck.ai](https://trypotluck.ai).

### Windows

1. Download `Potluck AI Setup <version>.exe` from [trypotluck.ai](https://trypotluck.ai).
2. Run it. Windows SmartScreen warns once because the Windows builds are not code-signed: click **More info**, then **Run anyway**. A SHA-256 is published for every build so you can check that the file is exactly what was released.
3. After install, open Potluck from the Start menu.

### Linux

Potluck ships a `.deb` for Debian, Ubuntu, and Pop!_OS, and an `.AppImage` for everything else. Both are x86-64.

**Debian / Ubuntu / Pop!_OS (`.deb`):**

1. Download `potluck-ai-desktop_<version>_amd64.deb` from [trypotluck.ai](https://trypotluck.ai).
2. Install it: `sudo apt install ./potluck-ai-desktop_<version>_amd64.deb` (this pulls any missing system libraries automatically).
3. Open **Potluck** from your applications menu.

**Other distributions (`.AppImage`):**

1. Download `Potluck AI-<version>.AppImage`.
2. Make it executable and run it: `chmod +x "Potluck AI-<version>.AppImage" && ./"Potluck AI-<version>.AppImage"`.

Turning on mesh networking installs a small background service the first time you enable it. You approve it once with your password (a standard system prompt); there is no terminal step.

### Command line

The `potluck` command-line tool is a separate install. On macOS and Linux it is available through Homebrew:

```bash
brew install newtorob/potluck/potluck
```

Standalone archives and the full command reference are in [`apps/cli/README.md`](../apps/cli/README.md).

### Build from source

See [Build from source](../README.md#build-from-source) in the repository README.

### What you need

- A reasonably modern machine. Potluck detects your hardware and recommends a model that fits, so a laptop is fine; more RAM and a GPU just let you run larger models.
- A few GB of free disk for your first model (the app shows the exact size before it downloads anything).
- Nothing else. No Docker, no Python, no separate services. It is all in the one installer.

---

## 2. First run: pick a model and choose local access

The first time you open Potluck it walks you through a short setup. It takes a couple of minutes.

**Welcome.** A quick intro to what Potluck is. Click **Get started**.

![The Potluck welcome screen](images/getting-started/01-welcome.jpg)

**Your hardware.** Potluck checks your CPU, GPU and available memory. These readings help determine which models can fit. Speed and answer quality still need a local check.

**Choose your first model.** Choose general use, coding, writing or analysis. Potluck suggests up to three models using the same ranking as `potluck models recommend --use coding`. Local answer checks come first; untested models are ranked by estimated capacity and catalog task guidance. The first suggestion is selected, and you can choose another.

Each option shows its size and whether its fit is estimated or its answers were checked here. Measured speed and checked context are shown only when available. Task matches are catalog guidance, not coding-quality or tool-reliability scores. If no model qualifies, free memory or disk space and **Check again**, or **Skip, I'll pick later**.

Click **Download and load** to begin. An already installed model needs an explicit **Load model** click. Choosing a task or viewing suggestions does not download or load anything. You can add more models later from the Models page.

![Model recommendations by intended use, with estimated fit and download size](images/getting-started/03-model-recommendations.png)

The model downloads with a visible progress bar and is checked against a known hash before it loads. This is the one part that can take a few minutes, depending on your connection and the model size.

**Choose local access or sign in.** You can use chat, manage local models, and pair machines on your LAN (`potluck pair`) without an account. Choose **Use on this machine** to continue locally. Signing in is only needed if you want cross-network WireGuard mesh routing through the coordinator.

![Potluck entry screen with Use on this machine above the optional email sign-in form](images/getting-started/04-local-entry.jpg)

To connect machines or use account features, enter your email and click **Send magic link**. Open the email and confirm the sign-in in Potluck. You can do this later from Settings → Account or when opening a feature that needs an account. Signing in keeps your local chats, models, and settings.

The local choice controls desktop chat. Downloading models and checking for updates still use the internet, and existing gateway or compute-sharing services keep their configuration. Setting up the inference gateway in Settings → Connect tools requires sign-in because it can route requests to other machines; an already enabled gateway can still be turned off without signing in.

If Big Model Mode is already using other machines, account-free chat asks you to open Models and load a model on this machine. Choosing local access does not stop or reconfigure that running model for you.

---

## 3. Use it

Open a new chat and type. With **Local only** selected, Chat uses the model loaded in this machine's runtime. A model configured for Big Model Mode (split inference) still uses its configured paired machines. Other app activities, such as signing in, checking for updates and downloading models, may also use the internet.

At the top of the chat there is a **routing selector** that decides where a request runs. A new installation defaults to **Local**, which uses this machine's loaded model. The app remembers your choice, so check the scope before sending each message. Once you connect multiple machines you own, you can also select **My machines**.

---

## 4. Add your own machines (LAN or household mesh)

If you install Potluck on more than one machine you own, you can connect them in two ways:

1. **Direct encrypted LAN pairing (no account, no root daemon):** Run `potluck pair` on one machine to display a 6-digit PIN, then `potluck pair <pin>` on the other machine. Traffic is authenticated with HMAC-SHA256 and encrypted with AES-256-GCM.
2. **Cross-network WireGuard household mesh (optional sign-in):** For machines on different networks, sign in with the same account on each machine, open **My machines**, choose **Add a machine** to get a pairing code, and enter that code on the second machine. Potluck includes its own WireGuard mesh and encrypted DERP relay fallback.

### Routing scopes at a glance

| Scope | Runs on | Who can see your prompt |
| --- | --- | --- |
| **Local** | This machine's loaded runtime (including any configured local split) | Only this machine (plus any paired split workers you started). |
| **My machines** | Machines you own, over encrypted LAN or your WireGuard mesh | Only the paired machine you own that processes the request. |

---

## Troubleshooting

**The app opened but nothing loads / "sidecar offline."** Give it 10 to 20 seconds on first launch while it unpacks. If it persists, quit and reopen.

**Settings could not load.** Choose **Retry** in Settings to reconnect without leaving the tab. If settings were already loaded, they stay visible when a refresh fails. Wait a moment and retry; if the problem persists, quit and reopen Potluck.

**Model download is slow or stalls.** It is a large file over your connection. It resumes; you can leave the Models page and come back. Every download is hash-verified before it loads, so a corrupt download is caught rather than used.

**A machine will not pair.** For direct LAN pairing (`potluck pair`), confirm both runtimes are running (`potluck up`) and port 8321 is allowed on your LAN firewall, or pass the machine IP explicitly (`potluck pair <ip> <pin>`). For cross-network WireGuard pairing, confirm both machines are signed in to the same account and show **connected** in **My machines**.

**Network unavailable in Chat.** Check your internet connection or local LAN link. You can choose **Local only** and use a loaded model while offline.

**Windows SmartScreen keeps warning.** Windows builds are not code-signed. Match the published SHA-256 if you want to verify integrity, then **More info -> Run anyway**.

Still stuck? Write to hello@trypotluck.ai.
