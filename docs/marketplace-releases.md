# Home Assistant Marketplace releases

## Publish an integration update

Increase `version` in the [integration manifest](../homeassistant/custom_components/xlights_beacon/manifest.json)
and merge it with the tested changes into `main`. Use a stable `MAJOR.MINOR.PATCH`
number such as `1.1.10`. Give the pull request a descriptive title. It becomes
the release notes for a merge commit. For other commits the publisher uses
the commit subject.

The [Marketplace workflow](https://github.com/CircuitSetup/xlights-beacon-marketplace/actions/workflows/publish.yml)
checks source `main` every 15 minutes and when the distribution workflow itself
changes on `main`. It publishes the oldest pending version first, one per run.
It builds from the exact commit that introduced that version on `main`, ignoring
intermediate versions on pull request branches and later edits at the same
version. Changes to the Bridge or MQTT app versions alone do not trigger an
integration release.

Check the [published releases](https://github.com/CircuitSetup/xlights-beacon-marketplace/releases)
for the version tag and link to the source commit. Each release contains the
integration under `custom_components/xlights_beacon/`, a root `hacs.json`,
the license and the setup guide.

## Run now or retry

Open **Publish HA Marketplace integration** in the distribution repository and
choose **Run workflow** on `main`. Leave both fields blank for the automatic
behavior. Optionally supply notes or enter the next version to prevent publishing
a different one. A new distribution repository with no stable releases requires
the current manifest version on the first run.

If the tag was pushed before a run stopped, the next run finishes publishing
only if the tag matches the package and source commit. Existing releases are
skipped. Use a higher version for corrections.

[GitHub can delay scheduled runs or disable them after 60 days of inactivity](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
If disabled, re-enable the workflow in the distribution repository's Actions tab.

## Maintain the publisher

The source repository serves the two Home Assistant OS apps.
[CircuitSetup/xlights-beacon-marketplace](https://github.com/CircuitSetup/xlights-beacon-marketplace)
serves the integration with the same `xlights_beacon` domain. Keep its
`.github/workflows/publish.yml` in sync with [marketplace/publish.yml](../marketplace/publish.yml).
It calls the [reusable workflow](../.github/workflows/marketplace-release.yml)
and uses the distribution repository's short-lived GitHub Actions token.

To preview the package locally, run this from the source repository root.

```sh
version=$(jq -r .version homeassistant/custom_components/xlights_beacon/manifest.json)
python3 tools/build-marketplace.py "$version" marketplace-preview
```

[Home Assistant's release and update guide](https://contributors.home-assistant.io/marketplace/guides/releases/) ·
[Marketplace repository layout](https://contributors.home-assistant.io/marketplace/reference/repository-structure/)
