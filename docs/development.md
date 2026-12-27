# Development

The unit tests need [uv](https://docs.astral.sh/uv/):

```sh
uv sync
uv run pytest -q
```

The end-to-end test runs two complete Home Assistant installations with simulated devices. It needs a disposable Docker host that you can reach over SSH and that has passwordless sudo. `--fast` shortens the waiting times, and `--esphome` and `--homekit` include ESPHome and HomeKit devices:

```sh
uv run --no-project --with aiohttp --with aiomqtt tests/e2e/run.py --host my-docker-host --fast
```

Give each release a new version in `custom_components/lifeboat/manifest.json` and `pyproject.toml`, then run `uv lock`. The main server compares its version with the standby's to tell the user when the standby is out of date.

On GitHub, a workflow runs the unit tests every Monday against the development version of Home Assistant, so a failure there usually means that the next release breaks something. To run it at any other time, open **Actions** > **Home Assistant dev** > **Run workflow**.
