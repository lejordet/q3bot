from io import BytesIO
import json
import logging
import time

import docker
import paho.mqtt.client as mqtt
import redis

from q3constants import CONFIG

logging.basicConfig(
    filename="mqtt.log",
    level=logging.ERROR,
    format="[%(asctime)s] {%(pathname)s:%(lineno)d} %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
# set up logging to console
console = logging.StreamHandler()
console.setLevel(logging.DEBUG)
# set a format which is simpler for console use
formatter = logging.Formatter("[%(asctime)s] %(name)-12s: %(levelname)-8s %(message)s")
console.setFormatter(formatter)
# add the handler to the root logger
logging.getLogger("").addHandler(console)

logger = logging.getLogger(__name__)


MQTTSERVER = CONFIG.get("mqtt", "q3mosquitto")
DCK = docker.from_env()
SHUTDOWN = False
SERVER_STATE = "unknown"
SERVER_STATE_TOPIC = "q3server/state"


def log_handler(all_lines=False):
    """Attach to container, and follow all incoming log lines
    - we might get these as single bytes"""
    q3 = DCK.containers.get("q3server")
    logger.info(f"Following container {q3}")

    line = BytesIO()
    last_r = False
    emit_line = False

    extra_kwargs = dict(follow=False)
    if not all_lines:
        extra_kwargs["tail"] = 0
        extra_kwargs["follow"] = True

    for ch in q3.logs(stream=True, timestamps=True, **extra_kwargs):
        if len(ch) > 1:
            # assume full line
            yield ch
        else:
            # single char/byte mode
            if ch == b"\x08":  # backspace
                line.seek(-1, 2)
                continue
            elif ch == b"\r":  # we wait for a \r\n combo before we emit a line
                last_r = True
            elif ch == b"\n":
                if last_r:
                    emit_line = True
                    last_r = False

            line.write(ch)
            if emit_line:
                yield line.getvalue()
                emit_line = False
                line = BytesIO()


def handle_log():
    """Attach to container, and follow all incoming log lines"""
    for line in log_handler():
        yield line.decode("utf-8").strip()


def handle_log_all():
    """Replay entire log, then stop following"""
    for line in log_handler(True):
        yield line.decode("utf-8").strip()


def parse_combined_line(line):
    line = " ".join(line)
    skip = 1 if line[0] == "\\" else 0
    fixed = line[skip:].split("\\")
    keys = fixed[::2]
    values = fixed[1::2]

    return dict(zip(keys, values, strict=False))


def parse_scores(line):
    obj = dict()
    # line looks like "score: NUM ping: NUM client: ID NAME".split(" ")
    i = 0
    while i < len(line):
        if line[i] == "score:":
            obj["score"] = int(line[i + 1])
        elif line[i] == "ping:":
            obj["ping"] = int(line[i + 1])
        elif line[i] == "client:":
            obj["clientid"] = line[i + 1]
            obj["n"] = line[i + 2]
        i += 1

    return obj


def parse_line(line):
    tokens = line.split(" ")
    buildobj = {"timestamp": tokens[0], "line": line}
    if tokens[1][-1] != ":":
        buildobj["action"] = "info"
        return None  # shortcut

    action = tokens[1][:-1]

    kval = {"timestamp": tokens[0], "line": line}
    buildobj["action"] = action
    buildobj["content"] = json.dumps(kval)  # dummy value, to ensure this is set
    if len(tokens) < 3:
        return buildobj

    idx = tokens[2]  # might not be an index, we'll figure it out
    if action in (
        "Item",
        "Hunk_Clear",
        "IP",
    ):
        return None
    elif action == "ClientConnect":
        buildobj["action"] = "Client"
        kval["action"] = "Connect"
        kval["clientid"] = idx
        buildobj["clientid"] = idx
        # self.clients[tokens[2]] = dict()  # unknown
        # no msg
    elif action == "ClientBegin":
        buildobj["action"] = "Client"
        kval["action"] = "Begin"
        kval["clientid"] = idx
        buildobj["clientid"] = idx
    elif action == "ClientDisconnect":
        buildobj["action"] = "Client"
        kval["action"] = "Disconnect"
        kval["clientid"] = idx
        buildobj["clientid"] = idx
    elif action == "ClientUserinfoChanged":
        buildobj["action"] = "Client"
        kval.update(parse_combined_line(tokens[3:]))
        kval["action"] = "InfoChanged"
        kval["clientid"] = idx
        buildobj["clientid"] = idx
    elif action == "score":
        buildobj["action"] = "Score"
        kval.update(parse_scores(tokens[1:]))
    elif action == "InitGame":
        kval.update(parse_combined_line(tokens[2:]))
    elif action == "Kill":
        kval["clientid"] = idx
        kval["targetid"] = tokens[3]
        kval["methodid"] = tokens[4][:-1]  # strip trailing ":"
        kval["n"] = tokens[5]
        kval["targetn"] = tokens[7]
        kval["method"] = tokens[9]
    elif action == "Exit":
        kval["reason"] = " ".join(tokens[2:])
    elif action == "Server":
        kval["mapname"] = idx
    else:
        logger.debug(f"Not sending {action}")
        return None

    buildobj["content"] = json.dumps(kval).encode("utf-8")
    return buildobj


def redis_line(buildobj):
    if isinstance(buildobj["content"], bytes):
        buildobj["content"] = buildobj["content"].decode("utf-8")
    return json.dumps(buildobj)


def on_connect(client, userdata, flags, rc, props):
    logger.info("Connected with result code " + str(rc))
    client.subscribe("q3bot/#")


def publish_server_state(client, state):
    global SERVER_STATE
    SERVER_STATE = state
    client.publish(SERVER_STATE_TOPIC, state, qos=1, retain=True)


def start_server(client):
    publish_server_state(client, "starting")
    try:
        q3 = DCK.containers.get("q3server")
        q3.reload()
        if q3.status != "running":
            q3.start()
            q3.reload()
        if q3.status != "running":
            raise RuntimeError(f"q3server did not start (state: {q3.status})")
        publish_server_state(client, "running")
    except docker.errors.NotFound:
        logger.exception("q3server container is missing")
        publish_server_state(client, "error")
    except Exception:
        logger.exception("Could not start q3server")
        publish_server_state(client, "error")


def stop_server(client):
    publish_server_state(client, "stopping")
    try:
        q3 = DCK.containers.get("q3server")
        q3.reload()
        if q3.status == "running":
            q3.stop(timeout=10)
            q3.reload()
        if q3.status != "running":
            publish_server_state(client, "stopped")
        else:
            raise RuntimeError("q3server is still running after stop request")
    except docker.errors.NotFound:
        logger.exception("q3server container is missing")
        publish_server_state(client, "error")
    except Exception:
        logger.exception("Could not stop q3server")
        publish_server_state(client, "error")


def publish_current_server_state(client):
    try:
        q3 = DCK.containers.get("q3server")
        q3.reload()
        publish_server_state(client, "running" if q3.status == "running" else "stopped")
    except docker.errors.NotFound:
        logger.error("q3server container is missing; create it with Docker Compose")
        publish_server_state(client, "error")
    except Exception:
        logger.exception("Could not inspect q3server")
        publish_server_state(client, "error")


def on_message(client, userdata, msg):
    global SHUTDOWN
    if msg.topic == "q3bot/shutdown":
        logger.info("Got shutdown signal")
        SHUTDOWN = True
    elif msg.topic == "q3bot/server/start":
        start_server(client)
    elif msg.topic == "q3bot/server/stop":
        stop_server(client)
    else:
        logger.info("%s %s", msg.topic, msg.payload)


def on_log(client, userdata, level, buff):
    console.debug(buff)


def main():
    src = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, "q3bot")
    src.on_connect = on_connect
    src.on_message = on_message
    src.enable_logger(logger)
    src.will_set("q3server/status", "offline", retain=True)
    src.connect(MQTTSERVER)

    src.loop_start()
    src.publish("q3server/status", "hello", retain=True)
    publish_current_server_state(src)

    rhost = CONFIG.get("redishost", "q3redis")
    rport = int(CONFIG.get("redisport", "6379"))
    rdb = int(CONFIG.get("redisdb", "0"))
    r = redis.Redis(host=rhost, port=rport, db=rdb)

    while not SHUTDOWN:
        try:
            q3 = DCK.containers.get("q3server")
            q3.reload()
            actual_state = "running" if q3.status == "running" else "stopped"
            if SERVER_STATE == "starting" and actual_state == "running":
                publish_server_state(src, "running")
            elif SERVER_STATE == "stopping" and actual_state == "stopped":
                publish_server_state(src, "stopped")
            elif SERVER_STATE not in ("starting", "stopping") and SERVER_STATE != actual_state:
                publish_server_state(src, actual_state)

            if actual_state != "running":
                time.sleep(1)
                continue

            for line in handle_log():
                obj = parse_line(line)
                if obj is None:
                    continue
                logger.info(f"Publishing {obj}")
                path = f"q3server/log/{obj['action']}"
                if "clientid" in obj:
                    path += f"/{obj['clientid']}"
                if "content" in obj:
                    res = src.publish(path, obj["content"], qos=2)
                    res.wait_for_publish()

                    robj = redis_line(obj)
                    r.rpush("q3log", robj)
                else:
                    logger.error(f"No content in {obj}")
                if SHUTDOWN:
                    break
            if not SHUTDOWN:
                time.sleep(1)
        except docker.errors.NotFound:
            if SERVER_STATE != "error":
                publish_server_state(src, "error")
            time.sleep(5)
        except Exception:
            logger.exception("Error following q3server logs")
            time.sleep(5)

    src.loop_stop()


if __name__ == "__main__":
    main()
