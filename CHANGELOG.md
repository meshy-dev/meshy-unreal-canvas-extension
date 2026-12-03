# Changelog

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
