---
description: Marks the end of a workflow that you will publish as a Nuke gizmo, and collects the workflow's results.
when_to_use: "Deprecated: for a new workflow you plan to publish with Publish to Nuke Gizmo, use the standard End Flow node instead. Keep it only in existing workflows that already use it."
---

**Deprecated.** Use End Flow instead. Publish to Nuke Gizmo works with the standard Start Flow and End Flow nodes. Workflows that use this node still open and publish.

Nuke End Flow marks the last node of a workflow that you want to use from inside Nuke. A workflow is a set of connected nodes in Griptape Nodes. When you publish it with **Publish to Nuke Gizmo**, the workflow becomes a gizmo, which is a custom node you add to the node graph in Nuke. The parameters you add to this node become the results the gizmo shows after it runs. See [Publishing a workflow as a gizmo](../guides/publishing-a-gizmo.md).

## When to use it

You have built a workflow that should become a gizmo you can drop into a Nuke script. End it with this node.

## What it needs

- Nothing to run it. It has no Nuke requirement of its own.
- A Nuke installation, to use the published gizmo. See [Setting up Nuke](../guides/nuke-setup.md).
- Pair it with [Nuke Start Flow](NukeStartFlow.md) at the other end of the workflow.

## Example

The style-transfer workflow from [Nuke Start Flow](NukeStartFlow.md) ends here. Add an `image` parameter to the end node and connect the styled image to it. In Nuke, the gizmo shows that image on its Outputs tab, and it is displayed through a Read node inside the gizmo.

## Parameters

Each parameter you add becomes a read-only result, called a knob in Nuke, on the gizmo's **Outputs** tab, with a **Copy Link** button beside it. The result is labelled with the parameter's display name, or with its name in capitalised words when it has no display name.

- Image, video, audio and file results are shown through a Read node inside the gizmo. A Read node loads a file into Nuke.
- When the workflow has more than one image, video, audio or file result, an **Active Output** menu on the Outputs tab picks which one the gizmo passes on.
- In a Nuke script, refer to a result with an expression such as `[value mygizmo_v01.caption_out]`. The knob name is the parameter name followed by `_out`.

### exec_in

Shown as **Succeeded**. Connect the last node of the workflow here when it succeeds.

### failed

Shown as **Failed**. Connect a node's failure output here to end the workflow on the failure path. The node records whether **Succeeded** or **Failed** was used.

### was_successful

Shows whether the workflow ended on the success path or the failure path. It is in the **Status** group, which starts collapsed. It stays inside Griptape Nodes and does not appear as a knob on the published gizmo.

### result_details

A message about how the workflow ended, in the **Status** group. Connect a text value to it. After a run it starts with `[SUCCEEDED]` or `[FAILED]`, followed on the next line by your message, or by "No details supplied by flow" when you gave none. It stays inside Griptape Nodes and does not appear on the published gizmo.
