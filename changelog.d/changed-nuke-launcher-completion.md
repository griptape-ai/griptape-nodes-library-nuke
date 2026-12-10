- **Breaking:** Rez and custom launchers for Nuke Script renders and baked copies must wait for
  Nuke to exit. A launcher that returns early can fail the job with
  `Nuke runner did not write an output manifest.` Update the launcher to keep Nuke in the
  foreground as described in the [Nuke setup guide](docs/guides/nuke-setup.md#adding-nuke-from-another-location).
  [#214](https://github.com/griptape-ai/griptape-nodes-library-nuke/issues/214)
