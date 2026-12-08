# Home Assistant Marketplace releases

The main project repository serves the two Home Assistant OS apps. Use a public
integration-only repository for Marketplace so both install paths remain
available. The integration keeps its existing `xlights_beacon` domain and
configuration entry.

## Set up the distribution repository

1. Create a dedicated public GitHub repository, such as
   `CircuitSetup/xlights-beacon-marketplace`, with an initialized `main` branch.
2. In the main project repository's **Settings → Secrets and variables →
   Actions**, set `MARKETPLACE_REPOSITORY` as a variable with the distribution
   repository's `owner/name`.
3. Set `MARKETPLACE_RELEASE_TOKEN` as an Actions secret. Use a fine-grained
   GitHub token scoped to the distribution repository with read/write
   **Contents** permission so it can push the package and publish releases.

## Publish an integration update

1. Use the version in `homeassistant/custom_components/xlights_beacon/manifest.json`
   for the first release. For updates, bump the version and merge the tested
   change to `main`. Use the exact `MAJOR.MINOR.PATCH` value without a prefix
   for the release tag.
2. Run **Publish HA Marketplace integration** from `main` in GitHub Actions.
   Enter that version and the notes users should see in Home Assistant.
3. Open the release link in the job log. The published release contains the
   integration under `custom_components/xlights_beacon/`, a root `hacs.json`,
   and the setup guide. Add that public repository as an **Integration** in
   **Settings → Marketplace**.

The workflow stages and checks the package before writing to GitHub. If a run
stopped after pushing the tag, rerun it with the same files to finish publishing.
Use a higher version when the files change. Bridge and MQTT app versions
continue to come from their own app manifests.

You can preview the package locally without publishing it:

```sh
python tools/build-marketplace.py 1.1.7 marketplace-preview
```

[Home Assistant's release and update guide](https://contributors.home-assistant.io/marketplace/guides/releases/) ·
[Marketplace repository layout](https://contributors.home-assistant.io/marketplace/reference/repository-structure/)
