---
title: How a Nuke Script run works
description: What the Nuke Script node does during a run, where its outputs are saved, and what its error messages mean.
---

The Nuke Script node takes a comp you built in Nuke, a `.nk` script, and runs it as one step of a Griptape workflow. A workflow is a set of connected nodes in Griptape Nodes. The node renders the comp in the background without opening Nuke's window, then passes the result to the next node. This page explains what happens during a run, where the outputs are saved, and what the error messages mean.

Inputs and outputs come from marks you make in Nuke with the Annotator panel. A Read node (loads a file into Nuke) marked as an input becomes an input on the node. A Write node (renders a file out of Nuke) marked as an output becomes an output on the node. See [The Griptape Annotator panel](annotator-panel.md).

## What happens in a run

The node starts Nuke in the background, opens your `.nk`, points each marked Read node at the file you supplied, applies any knob values you set (a knob is a setting on a Nuke node), and renders each marked Write node over the frame range. Your `.nk` file is not changed. Nuke's proxy mode is switched off for the run.

The render range applies to every output. An image output is one file. Mark the output as a Sequence to keep every frame in the range.

## Where outputs are saved

Each output is saved in the outputs folder of your Griptape Nodes project. With the default project layout:

| Marked as | You get | Where and how it is named |
|-----------|---------|---------------------------|
| ImageArtifact | One image | PNG, whatever file type the Write node was set to. Saved as `image_v001.png` in `outputs/images`. Each run saves a new number. |
| VideoUrlArtifact | One video | `.mp4`. Saved as `video_v001.mp4` in `outputs/videos`. Each run saves a new number. |
| Sequence | A frame sequence | PNG frames named `frame_####.png`, with four-digit numbers, in `outputs/images/<node name>/<output name>_v001`. A verified rerun replaces the requested frames at the same path and preserves frames outside that range. |

3D geometry is skipped. If the script declares only 3D outputs, the node reports that it produced none of its declared outputs.

Outputs appear in an **Outputs** group once the script has marked Write nodes. They fill in after a successful run.

## Inputs

Each Read node you mark as an input becomes an input on the node. It takes a file path (text), an image, a video, a blob or a frame sequence.

- An image or video that lives at a web address is downloaded before the render. Each download waits up to 30 seconds for a response.
- A frame sequence keeps its own first and last frame. If none of its frames fall inside `frame_start` to `frame_end`, the Griptape Nodes log shows the warning "Input sequence 'plate' covers frames 1-10 but the render range is 2001-2003; no input frame falls inside the render." and the render continues.
- A frame sequence with no frames stops the run. See below.
- Connect every input you marked. An input left empty gives its Read node an empty file path.

## When something goes wrong

The run does not start when:

- `script_path` is empty. The message is "script_path is required".
- The script is not at the path. The message is "Script not found: " followed by the full path.
- `script_path` uses a macro or variable that cannot be resolved. The message is "Could not resolve Script Path '...': unknown variable(s) " followed by the names.
- A direct launch has no executable configured. Set an absolute path for the chosen installation or use the node override.
- The Nuke program is missing. The message is "Nuke executable not found: " followed by the path.

If the node has no annotated inputs or outputs, it warns near Script Path and fails before launching Nuke. Turn off `nuke.empty_sidecar_is_error` in Library Settings if the script only needs to run on-open callbacks. An input-only script can run with either setting. A successful run with no declared outputs reports "Script ran. No outputs were rendered."

An unreadable sidecar fails the run with the file path and repair steps. If the sidecar and the node have different ports or controls, click **Refresh UI** before rendering or baking.

If the launcher cannot start, `result_details` names the launcher and gives the operating system error. If it exits with an error, `result_details` starts with "FAILURE: Nuke exited with return code" and includes the last five lines of stderr when available. An exit code of 0 still requires the Nuke runner to confirm success, even when there are no outputs. A runner failure reported through a wrapper that exits 0 still fails the render.

Nuke renders each sequence to a temporary location. It must write a nonempty file for every frame in the requested range before the sequence is published. When Nuke exits normally, the node lists missing or incomplete outputs in Status and publishes the verified ones. The run fails if no declared outputs can be published. A nonzero Nuke exit leaves the existing published outputs untouched. If a file write fails during sequence publication, the node fails and withholds the sequence output. Frames already replaced during that publication remain on disk.

Expand **Logs** on the node for a selection of Nuke's messages. The node keeps errors and warnings first and reports when it omits lines. After a nonzero exit, **Status** also includes the end of Nuke's error output when available.

Connect **Failed** to handle a render failure and continue the workflow. A sequence output directory or publication error follows the same path. A frame sequence input with no frames stops the workflow even when **Failed** is connected. The message is "Input 'plate' received a sequence with no frames (range 0 to -1). Check the upstream scan: the pattern matched nothing on disk."

## Baked copies

**Save Baked Copy** writes a `.nk` script with everything the workflow would feed it already applied, without rendering. You can hand it to a comp artist to open in Nuke.

- An input left empty keeps the file path stored in the script.
- Inputs that had to be downloaded are saved in the project's outputs folder instead of a temporary folder, so the baked copy can still find them.

## Messages from the buttons

Both buttons report "Nuke executable is not configured for this direct launch" when a direct launch needs an executable and none is configured. They report "Nuke executable must be an absolute path: " for a relative path and "Nuke executable not found: " for a missing file, followed by the path.

**Open in Nuke**:

- "Script not found: " followed by the path, when the script is missing.
- "script_path is not set", when the path is empty.

**Save Baked Copy**:

- "Set 'Baked Script Output Path' first." when the path is empty.
- "Baked copy saved to:" followed by the path on success.
- "Could not start Nuke launcher" followed by the command name and OS error if the launch fails.
- "Bake failed (exit N):" followed by the last 10 lines of Nuke's log when Nuke exits with an error.
- If the launcher exits successfully, the bake still requires the runner to confirm success and report the path of the saved copy.
