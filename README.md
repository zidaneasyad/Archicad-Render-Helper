# Archicad Render Helper

Turn a saved Archicad 3D view into a photo-real AI render, without losing your camera or your materials.

| What Archicad gives you | What you get back from the AI |
|---|---|
| ![Archicad 3D view](docs/example_base.jpg) | ![AI render](docs/example_render.jpg) |

The app is a small window that sits next to Archicad. It takes two pictures of your 3D view, works out
which material is where, writes the instruction (the "prompt") for the AI, and keeps every job in its own
folder so you can always see what you sent and what came back.

It does **not** change your building. It adds no views: it captures your own saved view, colours that window for a few
seconds and puts it back. The only thing it adds is one display setting you can delete any time.

> **Version 0.8 — public beta.** Runs straight from the Tapir Palette by adding this GitHub repo.
> Tested on Windows 11 with Archicad 30 and the Graphisoft sample project. Please report anything that
> breaks (see [Feedback](#feedback)).

**No AI calls, no API keys.** The app only talks to Archicad on your own PC. Google Flow is used in your
own browser with your own Google account, so anyone on the team can run it without any set-up on a server.

---

## What you need

| | |
|---|---|
| **Archicad** | Archicad 30, with your project open. Older versions are untested; automatic capture uses a command that may need Archicad 30. |
| **Tapir add-on** | Free. Download from [github.com/ENZYME-APD/tapir-archicad-automation](https://github.com/ENZYME-APD/tapir-archicad-automation) and install it in Archicad. |
| **Python 3.9+** | Already included with Tapir's script runner. If you run it yourself, get it from [python.org](https://www.python.org/downloads/). |
| **Pillow** *(needed for the colour pass)* | If it's missing, the app shows **Install Pillow (1 click)** on the Connect step and installs it for you (about 7 MB from pypi.org) into its own folder, `~/.archicad_render_helper`, so it works with Tapir's built-in Python too. |
| **Google Flow** | A Google account with [Flow](https://flow.google.com). The free plan works. |
| **Google Chrome** | For automatic renders (or Microsoft Edge). The app opens its own Chrome window once for you to sign in to Flow. |

Windows only for now. Mac support is planned.

## Install

### Easiest: run it from the Tapir Palette (no download)

1. In Archicad, open the **Tapir Palette** and choose **Add a GitHub repository**.
2. Paste this address and press **OK**:

   ```
   https://github.com/zidaneasyad/Archicad-Render-Helper
   ```
3. `tapir_ai_render_studio` appears in the palette's script list. Click it to start the app.
4. Optional, once: install Pillow for picture previews (see [What you need](#what-you-need)).

### Or download the file

1. Download `tapir_ai_render_studio.py` from this page (green **Code** button → **Download ZIP**, or the
   [latest release](../../releases)).
2. Put it in your Tapir scripts folder, or anywhere you like.
3. Open Archicad with your project, then start the app:
   - **From Archicad:** add the file to Tapir's script list and run it from the Tapir palette.
   - **Or from a terminal:** `python tapir_ai_render_studio.py`

The app finds Archicad by itself. If you have several Archicads open, choose one with
`python tapir_ai_render_studio.py --port 19724`.

## One-time setup (2 minutes, optional but recommended)

Archicad draws the "opening lines" (the diagonal swing lines) of doors and windows in 3D. The AI reads
them as cracks or cables. To hide them only for the AI pictures:

1. **Document → Model View → Model View Options.**
2. Select the combination you normally use and press **Duplicate**. Name the copy exactly
   **`AI Render - No Opening Lines`**.
3. In the copy, open **Detail level of door and window symbols (INT)** and switch off the opening
   lines for **3D** and **Section/Elevation**. Do the same under **Curtain wall** and **Skylight** options.
4. Press **OK**.

Set your saved view to use this combination (right-click the view → View Settings → Model View Options).
Without it, everything still works; the lines just stay visible.

---

## How to use it

The window has six steps down the left side. The blue button at the bottom right always does the next
thing, and **Back** takes you one step back. A step turns green with a ✓ when it's done.

### 1 · Connect

The two dots at the top right show whether **Archicad** and **Flow** are ready.

- Archicad turns green by itself. If it stays red, check that Archicad is open and Tapir is installed,
  then click the Archicad dot to try again.
- For Flow: click **Connect Flow (one time)**. A Chrome window opens on Flow with the app's own profile.
  Sign in with Google there; the app notices by itself. You can then close that window. From now on renders
  run in the background, and the app keeps them in one Flow project of their own.

### 2 · View

![View step](docs/setup.png)

1. Pick the saved 3D view you want to render. Any perspective or axonometric view works; it is never changed.
2. Choose how to colour-code it:
   - **Element group** *(recommended, ~30 s)* — every element type gets its own colour family; the
     three biggest kinds of each type in the picture get their own shade (for example sofa, TV and
     carpet are three shades of the "furniture" colour).
   - **No colour pass** — just the normal picture. Fastest, but the AI has to guess the materials.
   - **Material** *(experimental)* — one colour per material. Most precise, but Archicad freezes for
     10–20 minutes while it works. Not for Teamwork projects.
3. Press **Prepare views**. The app adds one Graphic Override combination, `AI Clown Pass`. No views are added.

### 3 · Capture

![Capture step](docs/capture.png)

1. In Archicad's Navigator, open **your saved view** (the one you picked).
2. Press **Capture both**. That's all. The app:
   - takes the shaded picture of the window as it is,
   - switches the same window to the `AI Clown Pass` colours and takes the colour-coded picture (~30 s),
   - puts your view's own colours and camera back.

**Don't touch the 3D window while it works.** Both pictures must line up pixel for pixel.
The capture size is the size of your 3D window, so make the window big for a sharp result.

### 4 · Legend

Each colour gets one line: the colour, what it is (from your model's materials), and how much of the
picture it covers. **Read the lines and fix any wording**: "c4_flo_parquet" → "warm oak parquet floor"
gives a much better render. Untick **use** to leave a line out of the prompt.

Then press **Write prompt**.

### 5 · Render

![Render step](docs/prompt.png)

- **Mood & light** — time of day, weather, atmosphere ("late afternoon sun, warm and calm").
- **Photo look** — focus, exposure, grain. Don't describe the camera position here: that would fight the
  camera lock.
- **Add / Avoid** — anything extra, and anything that must not appear.
- **Lock camera** *(keep on)* — tells the AI to keep your exact viewpoint.
- **Model** and **Images** — which Flow model and how many images. "Draft on the cheap model first"
  saves your premium credits.

Press **Render in Flow**. In the background the app uploads `base.png`, types the prompt, sets the number
of images and the aspect ratio, starts the render, shows its progress, downloads the results at full size
into the job's `out` folder and opens **Results**.

Not connected, or Flow changed its page? Use **Save & open Flow**: the app saves the job, copies the prompt
and opens Flow, and you upload `base.png` and paste the prompt yourself.

### 6 · Results

Press **Add images from Flow…** and pick the images you downloaded (or save them straight into the
job's `out` folder). Click the best one, then **Save best**. It is copied untouched (full resolution)
into `final/`, plus a lossless PNG.

---

## Where your files go

Every job gets its own folder in **Documents › AI Render Jobs**:

```
Interior_20261208-1654/
├─ base.png         shaded picture (this is what you upload to Flow)
├─ id.png           colour-coded picture
├─ group_sheet.png  colour legend as an image
├─ prompt.txt       the exact prompt you sent
├─ package.json     everything about the job: view, settings, legend, model
├─ out/             the images you got back from Flow
└─ final/           your chosen best image
```

## What the app adds to your Archicad project

All of it can be deleted safely. Running **Prepare** again reuses what's there and never duplicates it.

| Item | Name |
|---|---|
| Graphic Override rules + combination | group `AI Clown`, combination `AI Clown Pass` |
| Views | none (Material mode still adds `<your view> - AI-Base` and `- AI-Mat`, plus 3D styles `AI-Base` / `AI-Mat`) |

Older versions (0.5–0.6.1) added `<your view> - AI-Base` / `- AI-ID` views, 3D styles `AI-Base` / `AI-ID` and a
combination `AI Base Pass`. You can delete them: those copied views did not keep your camera.

No element, material or surface of your building is changed in Element group mode. In Material mode,
surfaces are recoloured for a few minutes and then restored exactly, with a backup on disk in case
Archicad is closed in between.

## Troubleshooting

| Problem | What to do |
|---|---|
| Archicad dot stays red | Archicad must be open with a project, and Tapir installed. Click the dot to retry. |
| The picture shows the wrong camera | The app captures what the 3D window shows. Open your saved view first. |
| "base and ID sizes differ" | The 3D window was resized between the two pictures. Capture both again. |
| The render changes the camera | Keep **Lock camera** on and remove camera words (wide angle, close-up…) from Photo look. The app warns you about these. |
| The AI forgot an object (e.g. a lamp) | Make its legend line more specific, or add it under **Add**. |
| Previews show only file names | Install Pillow: `pip install pillow`. |
| White walls described as a colour | Edit the legend line. Light paints are hard to tell apart in the colour pass. |

## Known limits

- **Windows only** for now.
- **Flow automation is beta**: Flow has no public API, so the app clicks Flow's page in its own Chrome window. If Google changes that page, a step stops with a clear message; use **Save & open Flow** until it is fixed. Renders use your own Flow credits.
- Tapir can't open a saved view, so you open it yourself (one click) before **Capture both**.
- The colour picture keeps your view's sky and ground (no API switches the 3D style); the building colours are unaffected.
- Colours apply to whole elements, not single faces.
- Lines drawn by objects' own scripts (lamp cords, for example) keep their own pen colour.

## Feedback

Found a bug or have an idea? Open an [issue](../../issues) with: your Archicad version, which step you
were on, and a screenshot of the app.

## Credits

Built on [Tapir](https://github.com/ENZYME-APD/tapir-archicad-automation) by ENZYME APD.
Example images use the Graphisoft Archicad sample project.
