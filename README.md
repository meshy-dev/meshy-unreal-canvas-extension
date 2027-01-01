# Meshy for Unreal Canvas

Generate pictures and 3D models with your own Meshy account inside Unreal Canvas, the AI workspace in Unreal Engine 5.9. You can make a picture from text or change one, make a mesh from a picture, from several views or from a text prompt, and then remesh, retexture or auto-rig it.

The plugin connects to Meshy's hosted MCP server (`https://mcp.meshy.ai/mcp`) and signs you in with your Meshy account through OAuth 2.1, so there is no API key to paste. Generations spend your Meshy credits.

It needs Unreal Canvas 0.21.0 or later (plugin API 1) and is tested on Unreal Canvas 0.24.0. You'll need a Meshy account, a network connection, and Git: Canvas downloads the plugin with your own Git. The worker uses only the Python standard library, so Canvas installs no Python packages for it.

## Install in Unreal Canvas

1. Open **Settings → Extensions → Install → From a git repository**.
2. Paste `https://github.com/meshy-dev/meshy-unreal-canvas-extension` into **Repository URL**.
3. Leave **Release tag** empty for the newest release, or enter a version tag such as `v0.1.2`, and select **Install**.
4. Under **Installed → Plugins**, find **Meshy for Unreal Canvas** and select **Allow**.

Installing from git needs a release tag. To try an untagged copy, put this folder in the plugins folder that **Settings → Extensions** names under **Plugins** (`%APPDATA%\com.epicgames.unrealcanvas\plugins` on Windows), then select **Allow**.

## Generate your first model

1. Select **Insert → Meshy for Unreal Canvas → Meshy Text to 3D**.
2. Write what to model in its settings (**Edit**, or the Inspector) and select **Run**.
3. On your first run, Meshy's sign-in page opens in your browser. Sign in and approve **Meshy for Unreal Canvas**. The run carries on and puts a textured GLB on the card.

## Manage your sign-in

The first Meshy run opens Meshy's sign-in page in your browser. You can also sign in ahead of time with the **Meshy Sign In** card (**Insert → Meshy for Unreal Canvas**). **Meshy Account Status** shows whether this computer is signed in, your credit balance and the downloads you have left. On the Free plan it says instead that saving a model may need a paid plan or extra downloads, since Meshy decides for each model.

- If your account or site changes during a run, check **Meshy Account Status** and switch back to the original account before recovering its tasks. Older local model links without an account cannot be used to look up a Meshy task.
- The session is kept for your operating-system account only: on Windows it is encrypted with DPAPI, on macOS it goes in the login Keychain, and on Linux in the Secret Service (`secret-tool`).
- To sign out, run `python scripts/meshy_auth.py logout` in the plugin's folder (the folder button on its row in **Settings → Extensions** opens it). You can also revoke **Meshy for Unreal Canvas** under **Settings → Profile → Authorized apps** on meshy.ai.
- For automation, a Meshy API key in the `MESHY_API_KEY` environment variable replaces the sign-in. It is read from the environment only and never saved.

## Generate

- **Text to image and image to image.** In the Image toolshelf (or an Image Generator card), choose **Meshy Image (Meshy account)** and write a prompt. With no picture connected it makes a new one; with a picture connected as its reference it makes a changed one, such as the same object from another side. Pick the aspect ratio in its settings.
- **Image to 3D.** In a Mesh card, choose **Meshy Image to 3D (Meshy account)** and connect one picture. The settings are the Meshy model, the texture model, texture and PBR, an optional texture prompt, geometry detail, topology, face count and pose. The models are Meshy latest, 7.5 and 7.1, and the low-poly T2.5 and T2; the texture models are Meshy 7 and Meshy N1. Geometry detail 2K or 4K is a finer pass of Meshy latest, 7.5 and 7.1, for paid plans and more credits; Text to 3D offers 2K. It needs triangles and no face count, because quads or a face count would remesh the finer detail away. Pick **T-pose** if you plan to rig the result. Canvas 0.21 passes a plugin's mesh model one picture only; for several views, use **Meshy Multi-View to 3D** below.
- **Text to 3D.** Place **Insert → Meshy for Unreal Canvas → Meshy Text to 3D**, write the prompt in its settings (**Edit**, or the Inspector), and select **Run**. In a graph, you can wire text into its prompt pin instead. With **Texture** on, Meshy makes a preview and then textures it, and you pay for both steps. With **Texture** off, you get the untextured preview. It is a card of its own because Canvas 0.21's Mesh card always hands a plugin's model a picture.
- **Multi-view to 3D.** In a Graph, add **Meshy Multi-View to 3D** (right-click → search "Meshy"), wire two to four pictures of the same object from different sides into **Front**, **View 2**, **View 3** and **View 4**, and run it. It offers Meshy latest and 7.5. It needs a Graph because a card on a canvas has no pins.
- **Remesh.** In a Graph, wire a model this plugin made into **Meshy Remesh**, and choose triangles or quads and a face count. Its texture is kept.
- **Retexture.** In a Graph, wire a mesh into **Meshy Retexture**, then write a texture prompt or wire a reference picture into **Reference picture**. Meshy textures from one of them, not both. A textured model, or a file from elsewhere, is uploaded to Meshy first.
- **Auto-Rig.** In an Auto-Rig card, choose **Meshy Auto-Rig (Meshy account)** and connect a textured humanoid made by this plugin on this computer. Meshy rigs only models it made itself. Under **Skeleton**, choose the skeleton the character gets: Mixamo by default, or another such as **UE5 Mannequin**. Its animations use the same one. Under **Result**, choose the rigged character or its walking or running animation.
- **Animate.** In a Graph, wire a character **Meshy Auto-Rig** made into **Meshy Animate**. Under **Library actions**, type a search such as *dance* in **Search** and press Enter, then pick matches to add them: up to 10 actions, played in order, 3 credits each. **Actions** stays editable, so you can also type an action's name or id. Under **Describe a motion**, write the movement (up to 400 characters), its length (2 to 10 seconds) and the mode: Prime costs 10 credits and Swift 3, plus 3 to play it on the character. The result is one GLB: each library action is an animation clip of its own, in the order listed, and a described motion is one clip. Running it again with the same library actions is free for 30 days.

## Credits, downloads and interrupted runs

- **Credits.** Text to 3D, Multi-View to 3D, Remesh, Retexture and Animate show what a run costs. Before a generation starts or uploads anything, the plugin compares your balance with Meshy's current prices, and stops with both numbers if the balance is short. Remesh, Auto-Rig and library animations can be free repeats, so Meshy checks the credits for those itself.
- **Downloads.** Each run downloads the model as GLB, and the download counts toward your monthly downloads if your Meshy plan has a limit. Meshy decides for each model whether your plan can download it. On the Free plan with no extra downloads, a card stops once before it spends credits and says that saving the model may need a paid plan or extra downloads; run it again to make the model anyway. If a download is refused, the model stays in your Meshy account and the card links to it. Running the card again tries to download that same model; to make a different one, change a setting or the prompt, or delete the model on meshy.ai first.
- **Interrupted runs.** If Meshy is busy or your connection drops after a task starts, a run waits and goes on. If it ends before its result is downloaded (you select **Stop**, the connection stays down, or a download is refused), the plugin keeps a local record scoped to your signed-in Meshy account and site for up to 30 days.
  - **Automatic resume (`Meshy Text to 3D` only):** running the exact same **Meshy Text to 3D** card again (same account, site, canvas, node, and settings) with a single unfinished record picks up that task automatically without paying again. Copying a card, placing a new card with the same prompt, switching canvases, editing settings, or switching accounts starts cleanly without claiming another card's task.
  - **Missing model after Stop or reopen.** Check **Refresh unfinished tasks** and **Show recent results** in **Meshy Recover Task** before running a generation card again. Text to 3D keeps the task unfinished until the card acknowledges the model. Once acknowledged, the card can start another paid run even if Canvas failed to import the file. Older versions may have removed the record after downloading it. If neither list shows it, check your [Meshy workspace](https://www.meshy.ai/workspace).
  - **Manual recovery (all eight card types):** cards without verified host card identifiers (**Meshy Image**, **Meshy Image to 3D**, **Meshy Multi-View to 3D**, **Meshy Remesh**, **Meshy Retexture**, **Meshy Auto-Rig**, **Meshy Animate**), ambiguous matches, and legacy records from earlier versions never auto-resume by matching parameters alone. Use the standalone **Meshy Recover Task** card (or **Recover saved task ID** on the three built-in cards for direct native output) to list and explicitly select one unfinished task for your current account. Manual recovery fetches only the selected task, never creates a new first step, and stops cleanly if no task is selected or the selection expires.
  - **If the second step fails or is canceled:** refresh **Meshy Recover Task** and select the task again. You can download the preview or check that the motion is ready without spending more credits. The task stays unfinished so you can choose **Approve next paid step** again to retry the texture or apply the motion. An unknown outcome never enables a retry.
  - **Checking a saved task again.** If the task has an ID but Meshy could not report its status, select it in **Meshy Recover Task** and run the card again to check. If Meshy rejected a texture or animation request and sign-in could not refresh, sign in to the original account to recover the preview or motion. Approve the next paid step again only if you want to continue.
  - **Multiple pictures.** Recovering an image task returns the first picture as the active result and the others as versions of the same card. Use the version history to switch pictures. If a download fails, refresh the list and retry the saved task.
  - **Recent results:** If Canvas fails to import a recovered file, open **Meshy Recover Task** and choose **Show recent results**. Select the result and run the card to download it again. This list includes results acknowledged by Text to 3D or Recover Task for the current account and site. The time is when the result step started (UTC). The short label distinguishes similar entries. Downloads never start a paid step or extend the original 30-day window. Refreshing, changing views or reopening the canvas clears the selection.
  - **Explicit new runs, unconfirmed requests, and two-step tasks:** when an unfinished task with the same settings exists and cannot be matched unambiguously to the same card, running the card stops before spending credits and guides you to **Meshy Recover Task**. To intentionally pay for a new generation anyway, check **Start new once** on custom cards, or paste the one-time confirmation code shown in the message into **One-time new-run code** on built-in cards. Each confirmation is bound to your account and site and valid for a single run. On custom cards the confirmation also belongs to that canvas and card. Editing settings or leaving the canvas clears it. If Meshy never confirmed a task ID (network drop or unknown acceptance during creation), the local record is kept and nothing is resent automatically; check [meshy.ai/workspace](https://www.meshy.ai/workspace) first. When recovering step 1 of a two-step run (Text to 3D preview or Animate motion) in **Meshy Recover Task**, step 2 is never started silently; enable **Approve next paid step** explicitly in **Meshy Recover Task** for that specific record if you want to pay for and run step 2.
- **Running again right after Stop.** A stopped run can take several seconds to end. On **Meshy Text to 3D**, running the same card again waits up to 20 seconds for it, then picks up its task; if a run on that same card is still active after 20 seconds, the second click stops instead of creating a duplicate task. Separate **Meshy Text to 3D** cards with the same settings run in parallel without blocking each other.
- **Models no longer offered.** A card saved with a model that is no longer available stops before it uploads anything and names the models it can use.

## Develop

```text
manifest.json                 plugin manifest (Canvas plugin API 1)
schemas/                      provider, models and the services Canvas lists
worker-specs/                 the Python worker Canvas runs for those services
scripts/meshy_worker.py       job handlers: imagegen, image, multiview, text, rig, animate, animations, remesh, retexture, runs, recover, login, status
scripts/meshy_mcp.py          stateless MCP client for the hosted server
scripts/meshy_auth.py         OAuth 2.1 sign-in, refresh and sign-out
scripts/meshy_store.py        the OS-protected session store
scripts/meshy_runs.py         per-account local records for verified text auto-resume and manual recovery
dist/index.js                 Text to 3D, Multi-View, Remesh, Retexture, Animate, Recover Task, Sign In and Status cards
tests/                        offline tests (python -m unittest discover -s tests)
tests/fixtures/               a saved copy of the hosted server's tools/list
publishing/                   the contract check and the version check that CI runs
```

`python scripts/meshy_mcp.py tools` prints the hosted server's tools and their input schemas. Use it to check the service schemas when Meshy adds a parameter.

### Checking against the hosted server

`publishing/check_mcp_contract.py` runs every job over every option the cards and service schemas offer, records each MCP call the worker would make, and checks it against the hosted server's `tools/list`: each argument against the tool's input schema, and each field the worker reads against its output schema. It also checks that the cards offer the same options as the service schemas. Nothing is generated and no credits are spent.

```bash
python publishing/check_mcp_contract.py --tools tests/fixtures/hosted-tools.json    # offline, as CI runs it
python publishing/check_mcp_contract.py --live                                       # against mcp.meshy.ai (signs in)
python publishing/check_mcp_contract.py --live --save tests/fixtures/hosted-tools.json
```

Run it live when Meshy changes the hosted tools, such as a new model or parameter. If it fails, change the worker, the schemas or the cards, then save the new copy so CI checks against it.

## Release

1. In the PR: bump `version` in `manifest.json` and add a `CHANGELOG.md` entry `## [X.Y.Z] - YYYY-MM-DD`.
2. After the merge: `gh release create vX.Y.Z`. CI fails the release if the tag, `manifest.json` and the newest `CHANGELOG.md` entry disagree.
