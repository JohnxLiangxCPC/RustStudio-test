// Observe first ACTIVE notifications in the short private PipeWire fixture.
// Never connect to the user's default daemon. The parent stops this process.
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <pipewire/pipewire.h>

struct observation {
    struct spa_hook listener;
    uint64_t serial;
    bool reported;
};

// A slot lives for the whole trial even if the server recycles the global ID.
static struct observation links[32];
static size_t count;

static void on_info(void *data, const struct pw_link_info *info)
{
    struct observation *link = data;
    if (link->reported || info->state != PW_LINK_STATE_ACTIVE)
        return;
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0)
        exit(2);
    uint64_t ns = (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
    link->reported = true;
    printf("%" PRIu64 " %" PRIu64 "\n", link->serial, ns);
    fflush(stdout);
}

static const struct pw_link_events link_events = {
    .version = PW_VERSION_LINK_EVENTS,
    .info = on_info,
};

static void on_global(void *data, uint32_t id, uint32_t permissions,
                      const char *type, uint32_t version, const struct spa_dict *props)
{
    (void)permissions;
    if (strcmp(type, PW_TYPE_INTERFACE_Link) != 0)
        return;
    const char *serial = props ? spa_dict_lookup(props, PW_KEY_OBJECT_SERIAL) : NULL;
    if (!serial || count >= sizeof(links) / sizeof(links[0]))
        exit(2);
    struct observation *slot = &links[count++];
    slot->serial = strtoull(serial, NULL, 10);
    struct pw_link *link = pw_registry_bind((struct pw_registry *)data, id, type,
                                            version < PW_VERSION_LINK ? version : PW_VERSION_LINK, 0);
    if (!link || pw_link_add_listener(link, &slot->listener, &link_events, slot) < 0)
        exit(2);
}

static const struct pw_registry_events registry_events = {
    .version = PW_VERSION_REGISTRY_EVENTS,
    .global = on_global,
};

int main(void)
{
    const char *remote = getenv("PIPEWIRE_REMOTE");
    if (!remote || strcmp(remote, "ruststudio-audio-test") != 0)
        return 2;
    pw_init(NULL, NULL);
    struct pw_main_loop *loop = pw_main_loop_new(NULL);
    if (!loop)
        return 2;
    struct pw_context *context = pw_context_new(pw_main_loop_get_loop(loop), NULL, 0);
    if (!context)
        return 2;
    struct pw_core *core = pw_context_connect(context, NULL, 0);
    if (!core)
        return 2;
    struct pw_registry *registry = pw_core_get_registry(core, PW_VERSION_REGISTRY, 0);
    struct spa_hook listener = {0};
    if (!registry || pw_registry_add_listener(registry, &listener, &registry_events, registry) < 0)
        return 2;
    return pw_main_loop_run(loop) < 0;
}
