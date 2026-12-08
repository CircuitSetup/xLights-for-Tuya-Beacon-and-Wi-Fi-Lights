# Home Assistant Marketplace releases

The main project repository serves the two Home Assistant OS apps. Use a public
integration-only repository for Marketplace so both install paths remain
available. The integration keeps its existing `xlights_beacon` domain and
configuration entry.

## Set up the distribution repository

The public distribution repository is
[CircuitSetup/xlights-beacon-marketplace](https://github.com/CircuitSetup/xlights-beacon-marketplace).
Its `.github/workflows/publish.yml` comes from [marketplace/publish.yml](../marketplace/publish.yml).
That workflow calls the source project's reusable workflow and uses the
distribution repository's short-lived GitHub Actions token to publish.

## Publish an integration update

1. Use the version in `homeassistant/custom_components/xlights_beacon/manifest.json`
   for the first release. For updates, bump the version and merge the tested
   change to `main`. Use the exact `MAJOR.MINOR.PATCH` value without a prefix
   for the release tag.
2. In the [distribution repository's Actions tab](https://github.com/CircuitSetup/xlights-beacon-marketplace/actions),
   run **Publish HA Marketplace integration** from `main`. Enter that
   version and the notes users should see in Home Assistant.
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
