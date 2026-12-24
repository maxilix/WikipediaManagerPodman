# Tests

```bash
cd manager && python3 -m unittest -v
```

No container or network needed: aria2 and kiwix-serve are faked, download.kiwix.org is a saved listing (`fixtures/`).

To try a change for real, use small editions (`wikipedia_en_ray-charles_mini`, `wikipedia_fr_climate-change_mini`) and a throwaway container:

```bash
mkdir -p /tmp/wzm/{zim,incoming,torrents,state}
printf '<library version="20110515">\n</library>\n' > /tmp/wzm/library.xml
podman build -t localhost/wikipedia-manager:test \
    --build-arg KIWIX_IMAGE=ghcr.io/kiwix/kiwix-serve:3.8.2 manager
podman run --rm -d --name wzm-test --userns keep-id:uid=1001,gid=1001 \
    -p 18091:18091 -e MANAGER_PORT=18091 -v /tmp/wzm:/data:z \
    localhost/wikipedia-manager:test     # http://localhost:18091/
podman stop wzm-test
```
