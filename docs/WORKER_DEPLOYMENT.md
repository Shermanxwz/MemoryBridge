# Worker deployment

Build the API and worker from the same reviewed tree. The Compose example is designed
for Linux and expects a separate local Qdrant. Keep the API, the worker, the spool
and the target collection names consistent. Set secrets on the host only.

```sh
docker compose config --quiet
docker compose build memorybridge worker
```

For managed containers, [the worker builder](../scripts/build_worker_image.py)
creates a deployment-specific image manifest. Review `--help` and explicitly set
the base image and tag for your own installation. Verify the installed package
and console launcher before any rollout. Preserve the previous deployment's
image ID and configuration until queue processing, search and recovery are verified.
Do not copy a worker image manifest between hosts.
