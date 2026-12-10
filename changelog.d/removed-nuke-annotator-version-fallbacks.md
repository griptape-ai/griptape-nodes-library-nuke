- **Breaking:** Nuke Script **Open in Nuke** no longer reads the Nuke version from the executable
  path, and the `nuke.annotator_nuke_version` Engine Setting is removed. When the executable prints
  no version for `--version`, **Open in Nuke** reports an error and does not start Nuke.
  [#231](https://github.com/griptape-ai/griptape-nodes-library-nuke/issues/231)
