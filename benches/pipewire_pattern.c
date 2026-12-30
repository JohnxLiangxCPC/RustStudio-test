// Test-only RGB producer. The runner supplies an already connected private
// PipeWire Unix socket on stdin. Never connect to a desktop or open a device.
#include <pipewire/pipewire.h>
#include <spa/param/video/format-utils.h>
#include <inttypes.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

enum { NS = 1000000000 };

struct pattern {
    struct pw_main_loop *main;
    struct pw_loop *loop;
    struct pw_stream *stream;
    struct spa_source *timer;
    uint32_t width, height, fps;
    uint8_t row[1920 * 3];
    uint64_t start, next, frames, busy;
    bool failed, awaiting_stop;
    // Short 720p30 measurements stop before the stripe position wraps.
    bool marked, omit, boundary;
    char slot_log[90];
};

static uint64_t now_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0)
        abort();
    return (uint64_t)ts.tv_sec * NS + ts.tv_nsec;
}

// Round each deadline up, so sampling the clock at that deadline always
// selects the intended slot. There is no accumulated period rounding.
static uint64_t offset_ns(uint64_t slot, uint32_t fps)
{
    return (slot * NS + fps - 1) / fps;
}

static uint64_t picture_pts(const struct pattern *p, uint64_t slot)
{
    return p->start + offset_ns(slot, p->fps);
}

static uint64_t slot_at(uint64_t elapsed_ns, uint32_t fps)
{
    return elapsed_ns * fps / NS;
}

enum tick_action { IGNORE, TRIGGER, WAIT_FOR_STOP, DRIVER_ERROR };

static enum tick_action action(const struct pattern *p, bool driving)
{
    if (!p->start)
        return IGNORE;
    if (p->awaiting_stop)
        return DRIVER_ERROR;
    if (driving)
        return TRIGGER;
    // On unlink the driver flag can clear before the state change callback.
    // Only allow this after delivery, and only through the next deadline.
    return p->frames ? WAIT_FOR_STOP : DRIVER_ERROR;
}

static void fail(struct pattern *p, const char *message)
{
    fprintf(stderr, "Pattern source failed: %s\n", message);
    p->failed = true;
    pw_main_loop_quit(p->main);
}

static void arm(struct pattern *p, uint64_t slot)
{
    uint64_t at = p->start + offset_ns(slot, p->fps);
    struct timespec ts = { .tv_sec = at / NS, .tv_nsec = at % NS };
    if (pw_loop_update_timer(p->loop, p->timer, &ts, NULL, true) < 0)
        fail(p, "timer update");
}

static void tick(void *data, uint64_t expirations)
{
    (void)expirations;
    struct pattern *p = data;
    switch (action(p, pw_stream_is_driving(p->stream))) {
    case IGNORE:
        return;
    case WAIT_FOR_STOP:
        p->awaiting_stop = true;
        arm(p, slot_at(now_ns() - p->start, p->fps) + 1);
        return;
    case DRIVER_ERROR:
        fail(p, "stream did not drive the private graph");
        return;
    case TRIGGER:
        if (pw_stream_trigger_process(p->stream) < 0)
            fail(p, "stream trigger failed");
    }
}

static void prepare_bars(struct pattern *p)
{
    uint32_t margin = 0;
    for (uint32_t x = margin; x < p->width - margin; ++x) {
        uint32_t bar = (x - margin) * 8 / (p->width - 2 * margin);
        for (unsigned channel = 0; channel < 3; ++channel)
            p->row[x * 3 + channel] = (bar >> channel) & 1 ? 200 : 30;
    }
}

static void draw(const struct pattern *p, uint8_t *pixels, uint64_t slot)
{
    uint32_t stride = p->width * 3;
    uint32_t stripe = 8;
    uint32_t margin = 0;
    uint32_t top = (slot % (p->height / stripe)) * stripe;
    for (uint32_t y = 0; y < p->height; ++y) {
        uint8_t *row = pixels + y * stride;
        memcpy(row, p->row, stride);
        if (y >= top && y < top + stripe)
            memset(row + margin, 0xff, stride - margin * 2);
    }
}

static void process(void *data)
{
    struct pattern *p = data;
    if (p->failed || !p->start || p->awaiting_stop)
        return;
    uint64_t slot = slot_at(now_ns() - p->start, p->fps);
    if (slot < p->next) {
        arm(p, p->next);
        return;
    }
    if (p->marked && slot >= sizeof(p->slot_log)) {
        fail(p, "ambiguous stripe after one full turn");
        return;
    }
    if ((p->omit && (slot == 14 || slot == 29)) ||
        (p->boundary && slot >= 29 && slot <= 31)) {
        // Keep the original clock and do not take a buffer on these slots.
        p->slot_log[slot] = 'X';
        p->next = slot + 1;
        arm(p, p->next);
        return;
    }
    struct pw_buffer *buffer = pw_stream_dequeue_buffer(p->stream);
    if (buffer) {
        struct spa_buffer *b = buffer->buffer;
        struct spa_meta_header *header = spa_buffer_find_meta_data(b, SPA_META_Header, sizeof(*header));
        uint32_t stride = p->width * 3, size = stride * p->height;
        if (!header || b->n_datas != 1 || !b->datas[0].data || !b->datas[0].chunk ||
            b->datas[0].maxsize < size) {
            // Fatal negotiation error. Quit without publishing an invalid
            // picture. The main loop destroys the stream and its entire pool,
            // including this outstanding buffer, even on PipeWire 1.0.
            fail(p, "missing header or packed RGB plane");
            return;
        }
        struct spa_data *plane = &b->datas[0];
        uint8_t *pixels = plane->data;
        draw(p, pixels, slot);
        *plane->chunk = (struct spa_chunk){ .stride = stride, .size = size };
        *header = (struct spa_meta_header){ .seq = slot, .pts = picture_pts(p, slot) };
        if (pw_stream_queue_buffer(p->stream, buffer) < 0) {
            fail(p, "buffer submission");
            return;
        }
        p->frames++;
    } else {
        p->busy++;
    }
    if (p->marked)
        p->slot_log[slot] = buffer ? 'T' : 'B';
    p->next = slot + 1;
    // Never replay a backlog, including deadlines missed while drawing.
    arm(p, slot_at(now_ns() - p->start, p->fps) + 1);
}

static void state(void *data, enum pw_stream_state old, enum pw_stream_state current, const char *error)
{
    struct pattern *p = data;
    if (current == PW_STREAM_STATE_ERROR)
        fail(p, error ? error : "stream error");
    else if (current == PW_STREAM_STATE_STREAMING) {
        p->start = now_ns();
        arm(p, 0);
    } else if (old == PW_STREAM_STATE_STREAMING || current == PW_STREAM_STATE_UNCONNECTED) {
        p->start = 0;
        pw_main_loop_quit(p->main);
    }
}

static void format(void *data, uint32_t id, const struct spa_pod *param)
{
    struct pattern *p = data;
    if (id != SPA_PARAM_Format || !param)
        return;
    uint8_t bytes[512];
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(bytes, sizeof(bytes));
    struct spa_pod_frame buffers;
    spa_pod_builder_push_object(&b, &buffers, SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers);
    spa_pod_builder_add(&b, SPA_PARAM_BUFFERS_buffers, SPA_POD_CHOICE_RANGE_Int(6, 2, 8), 0);
    spa_pod_builder_add(&b,
        SPA_PARAM_BUFFERS_blocks, SPA_POD_Int(1),
        SPA_PARAM_BUFFERS_size, SPA_POD_Int(p->width * p->height * 3),
        SPA_PARAM_BUFFERS_stride, SPA_POD_Int(p->width * 3), 0);
    const struct spa_pod *params[] = {
        spa_pod_builder_pop(&b, &buffers),
        spa_pod_builder_add_object(&b, SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,
            SPA_PARAM_META_type, SPA_POD_Id(SPA_META_Header),
            SPA_PARAM_META_size, SPA_POD_Int(sizeof(struct spa_meta_header))),
    };
    if (!params[0] || !params[1] || pw_stream_update_params(p->stream, params, 2) < 0)
        fail(p, "buffer negotiation");
}

static const struct pw_stream_events events = {
    PW_VERSION_STREAM_EVENTS, .state_changed = state, .param_changed = format, .process = process,
};

int main(int argc, char **argv)
{
    if (argc != 2)
        return 2;
    struct pattern p = { .width = 1920, .height = 1080, .fps = 30 };
    if (!strcmp(argv[1], "marked-720p30") || !strcmp(argv[1], "omit-720p30") ||
        !strcmp(argv[1], "boundary-720p30")) {
        p.marked = true;
        p.omit = !strcmp(argv[1], "omit-720p30");
        p.boundary = !strcmp(argv[1], "boundary-720p30");
        memset(p.slot_log, '.', sizeof(p.slot_log));
        p.width = 1280;
        p.height = 720;
    } else if (strcmp(argv[1], "1080p30"))
        return 2;
    struct sockaddr_storage peer;
    socklen_t length = sizeof(peer);
    if (getpeername(STDIN_FILENO, (struct sockaddr *)&peer, &length) || peer.ss_family != AF_UNIX)
        return 2;
    prepare_bars(&p);
    pw_init(NULL, NULL);
    p.main = pw_main_loop_new(NULL);
    if (!p.main)
        return 1;
    p.loop = pw_main_loop_get_loop(p.main);
    struct pw_context *context = pw_context_new(p.loop, NULL, 0);
    if (!context)
        return 1;
    struct pw_core *core = pw_context_connect_fd(context, STDIN_FILENO, NULL, 0);
    if (!core)
        return 1;
    p.stream = pw_stream_new(core, "Timed pattern", pw_properties_new(
        PW_KEY_NODE_NAME, "studio-mock", PW_KEY_MEDIA_CLASS, "Video/Source", NULL));
    p.timer = pw_loop_add_timer(p.loop, tick, &p);
    if (!p.stream || !p.timer)
        return 1;
    struct spa_hook listener;
    pw_stream_add_listener(p.stream, &listener, &events, &p);
    uint8_t bytes[512];
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(bytes, sizeof(bytes));
    struct spa_video_info_raw info = {
        .format = SPA_VIDEO_FORMAT_RGB, .size = { p.width, p.height }, .framerate = { p.fps, 1 },
    };
    const struct spa_pod *param = spa_format_video_raw_build(&b, SPA_PARAM_EnumFormat, &info);
    if (!param || pw_stream_connect(p.stream, PW_DIRECTION_OUTPUT, PW_ID_ANY,
            PW_STREAM_FLAG_DRIVER | PW_STREAM_FLAG_MAP_BUFFERS | PW_STREAM_FLAG_NO_CONVERT,
            &param, 1) < 0 || pw_main_loop_run(p.main) < 0)
        return 1;
    spa_hook_remove(&listener);
    pw_loop_destroy_source(p.loop, p.timer);
    pw_stream_destroy(p.stream);
    pw_core_disconnect(core);
    pw_context_destroy(context);
    pw_main_loop_destroy(p.main);
    pw_deinit();
    printf("slots=%" PRIu64 " frames=%" PRIu64 " busy=%" PRIu64 "\n", p.next, p.frames, p.busy);
    if (p.marked)
        printf("markers=%.*s\n", (int)p.next, p.slot_log);
    return p.failed || !p.frames;
}
