- **Breaking:** Nuke Script **Open in Nuke** no longer reads the Nuke version from the executable
  path, the `nuke.annotator_nuke_version` Engine Setting, or an installation's
  `annotator_nuke_version` field, which is now ignored. When the executable prints no version for
  `--version`, **Open in Nuke** reports an error and does not start Nuke.
  [#231](https://github.com/griptape-ai/griptape-nodes-library-nuke/issues/231)
