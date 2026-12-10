- Nuke Script **Open in Nuke** asks the Nuke executable it opens for its version with `--version`
  to choose the Annotator build. It asks once per executable path and environment, off the engine's
  event loop, and shows **Checking Nuke version** on the button meanwhile. When the check fails it
  says whether the executable could not start, exited with an error, timed out, or printed no
  version. It does not open a Nuke with no Annotator build.
  [#231](https://github.com/griptape-ai/griptape-nodes-library-nuke/issues/231)
