# Changelog

## [0.1.2] - 2027-01-01

### Fixed

- A saved task with an ID can be checked again after a long period without a clear status.
  A request without a confirmed task ID still requires a workspace check.
- If Meshy rejects a step and sign-in cannot refresh before retrying, you can recover the
  completed preview or motion. Starting the next paid step requires fresh approval.
- **Meshy Recover Task** returns all pictures from a saved image task, including recent results.
  The first picture is active. The others are available as separate versions.
- Refreshing tasks, choosing **Start new once** and searching for animations no longer register
  as pending generations. The Inspector can retain the selected task when it reloads during a run.
- Text to 3D keeps a completed task available until the card acknowledges the model. If Canvas
  cannot import it afterward, use **Show recent results** in **Meshy Recover Task** to download it.
- Paid runs stop if the account or site changes during sign-in or cannot be confirmed. A second click
  while the first run is preparing its request cannot start a duplicate task.
- A failed texture or animation step keeps the finished preview or motion available for recovery.
  Retrying that step requires new approval. Unconfirmed requests are never replayed.

### Added

- Meshy 7.5 in Meshy Image to 3D, Meshy Text to 3D and Meshy Multi-View to 3D, with 2K and 4K geometry
  detail where the card offers it.
- **Skeleton** in Meshy Auto-Rig: UE5 Mannequin, Meshy's own, Unity Humanoid and others. The default is
  still Mixamo's, so a card you already use makes the same rig. Animations use the rig's skeleton.
- Interrupted runs are saved locally per signed-in Meshy account and site for up to 30 days.
  **Meshy Text to 3D** automatically picks up an unfinished task only when the exact same card (same
  account, site, canvas, node and effective settings) has one matching record; new cards, copied cards
  and other canvases never claim another card's task.
- Standalone **Meshy Recover Task** card for manual recovery across all eight card types (plus direct
  **Recover saved task ID** compatibility on the three built-in cards): list and select unfinished tasks
  for your current account with task type, timestamp and status. An empty list shows a message in the card.
  If the card cannot read the worker result, refresh to retry the task. Once the card acknowledges a
  completed result, it normally leaves the list. If Canvas fails to import it, choose **Show recent
  results** on the recovery card, select the result and run the card again. This works after a refresh
  or reopening the canvas. Downloading a recent result never starts a paid step.
  Recovery never starts a new first step or silently enters a second paid step. Only **Meshy Recover Task**
  offers next-step approval. Explicit new-run overrides and next-step approvals are single-use (account-bound one-shot
  confirmations on custom cards and one-time confirmation codes on built-in cards) so retries,
  double-clicks, record switches, refreshes, parameter edits, copies, or reopened canvases never reuse a
  prior paid approval.
- Before a generation spends credits or uploads anything, the card compares your balance with Meshy's
  current prices and stops with both numbers if it is short. If credits run short between the two steps of
  a run, the card says that the first one is kept, and the next run goes on from it. Meshy Text to 3D,
  Meshy Multi-View to 3D and Meshy Retexture show what a run costs.
- On the Free plan with no extra downloads, a card that makes a model stops once before it spends credits
  and says that saving the model may need a paid plan or extra downloads. Run it again to make the model
  anyway.

### Changed

- Meshy 6 and Meshy 6 Lite are gone from every card, and Meshy 7 from the models of the three 3D cards; it
  stays as a texture model. A card saved with one of them stops before it uploads anything and names the
  models it can use.
- 2K or 4K geometry detail together with quads or a face count is refused before anything is uploaded: the
  remesh would discard the detail you pay extra for.
- When Meshy refuses a download, the card says the model is kept in your Meshy account, links to it and to
  the plans, and says how to make a different one instead.
- A run asks Meshy to answer as soon as a task finishes, instead of asking every 3 seconds.

### Fixed

- If saved tasks cannot be read, Meshy Recover Task reports the problem and rerunning a card stops
  before creating another task.
- Meshy Retexture asked for a prompt, a reference picture or both, but Meshy takes one of them. The card
  now says so, and refuses both before it uploads anything.
- A server error, or an answer that Meshy is temporarily unavailable, no longer ends a run whose task has
  started: the run waits and goes on.
- When Meshy does not confirm that a generation started, the card no longer says that it did not, keeps
  the local record, and stops without automatically resending a potentially billable create request until
  you check meshy.ai/workspace.
- Meshy Remesh, Meshy Auto-Rig and library actions in Meshy Animate no longer repeat an old failure for 30
  days after a create that failed, and make a new result when the first one was deleted on meshy.ai.
- Meshy Account Status shows the downloads you have left again.

### Known issues

- If a nested Graph cannot pick up a generation, do not rerun the outer Graph. Rerunning can spend
  credits again. In **Meshy Recover Task**, check **Show recent results** for each model first, then check
  unfinished tasks and your Meshy workspace.
- For a preview already waiting for texture approval, choose **Approve next paid step** before
  downloading if you want to texture it as part of the same task. Downloading just the preview
  can archive it. Connect the downloaded model to **Meshy Retexture** for a separate paid texture
  without generating another preview.
- If the preview is still unfinished but the recovery card keeps asking you to select a task,
  add a **Meshy Recover Task** card that has never run. On the original account and site, refresh
  unfinished tasks and select the original preview. If you want to pay for texturing, check
  **Approve next paid step** again and click **Run** once.

## [0.1.1] - 2026-12-03

### Changed

- Sign-in uses the client Meshy registered for this plugin instead of registering a new one on each
  install, so Meshy's consent page and your authorized apps show it as Meshy for Unreal Canvas. If you
  signed in with 0.1.0, you stay signed in; your next sign-in uses the registered client.

## [0.1.0] - 2026-12-02

### Added

- First version of Meshy for Unreal Canvas, a plugin for Unreal Canvas 0.21 or later (plugin API 1;
  tested on 0.24.0) in Unreal Engine 5.9. It signs in with your Meshy account through OAuth 2.1 (no API key to paste) and calls
  Meshy's hosted MCP server (`https://mcp.meshy.ai/mcp`). Its Python worker uses the standard library
  only, so Canvas installs no packages for it.
- **Meshy Image (Meshy account)** in the Image toolshelf: text to image, or image to image when a
  picture is connected as its reference.
- **Meshy Image to 3D (Meshy account)** for Mesh cards, with the Meshy model, texture model, PBR maps,
  texture prompt, geometry detail (Meshy 7's 2K and 4K passes), topology, face count and pose.
- **Meshy Text to 3D** card: a preview, then a texture when Texture is on.
- When Meshy is not offering a tool to your sign-in, the card says so instead of showing the server's
  raw refusal.
- **Meshy Multi-View to 3D**, **Meshy Remesh** and **Meshy Retexture** nodes for Graphs, and
  **Meshy Auto-Rig (Meshy account)** for Auto-Rig cards, with the walking and running animations.
- **Meshy Animate** node for Graphs: a character Meshy Auto-Rig made plays up to 10 actions of Meshy's
  animation library in order, found by searching the library from its settings, or a motion described in
  words (2 to 10 seconds), as one GLB: one animation clip per library action, in order, or one for the
  motion.
- **Meshy Sign In** and **Meshy Account Status** cards. Account Status shows your credits and how many
  downloads your plan has left. A sign-in left unfinished in the browser for 10 minutes stops and says
  to finish it and run the card again.
- Quads or a face count turn on Meshy's remesh; options a model cannot take (a quad mesh from a
  smart-topology model, PBR maps from Meshy N1, a texture resolution a texture model does not make,
  a prompt over 800 characters) are refused before anything is uploaded or charged.
- Running a remesh or a rig again on the same model and settings answers from the first task for
  30 days, without a second charge; after a take that failed, running it again starts a new one. A
  network outage after a task starts is waited out instead of losing the result.
- `publishing/check_mcp_contract.py`: checks every call the worker makes against the hosted MCP's
  tools, live or against the saved copy in `tests/fixtures/`, and lists the tools, parameters and
  values the server offers that the plugin does not use yet.
