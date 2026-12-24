# MQTT failover

If your MQTT broker runs on the main server, your MQTT devices are lost along with it. This page describes how to add a second broker on the standby and let devices switch between the two. Lifeboat itself does not manage brokers.

The setup has three parts:

- **A broker on the standby**, which receives a copy of all messages through a bridge.
- **HAProxy** on a machine that stays up, such as the router. It forwards connections to whichever broker is running and prefers the main one.
- **One address for everyone.** Your devices and the MQTT integration of *both* Home Assistants use HAProxy's address as their broker.

In container tests, devices moved to the standby's broker within 60 seconds of a failure and back within 2 minutes of the main broker's return.

The examples are for a plain Mosquitto, for example in a container. They do not apply to the Mosquitto broker app of Home Assistant OS. In them, `192.0.2.1` is HAProxy, `192.0.2.10` the main server and `192.0.2.20` the standby.

## HAProxy

`haproxy.cfg`:

```haproxy
defaults
  mode tcp
  timeout connect 3s
  timeout check 3s
  timeout client 5m
  timeout server 5m

listen mqtt
  bind 192.0.2.1:1883
  option tcp-check
  tcp-check connect
  # Sends an MQTT CONNECT and accepts any reply, even a refused login.
  tcp-check send-binary 100f00044d5154540402000a0003686170
  tcp-check expect binary 2002
  server main 192.0.2.10:1883 check inter 10s fall 3 rise 6 on-marked-down shutdown-sessions on-marked-up shutdown-backup-sessions
  server standby 192.0.2.20:1883 check inter 10s fall 3 rise 2 backup
```

## Standby broker

`mosquitto.conf` on the standby:

```conf
persistence true
persistence_location /mosquitto/data/

listener 1883
allow_anonymous false
password_file /mosquitto/config/passwd

connection main
address 192.0.2.10:1883
topic # in 1
notifications_local_only true
try_private true
cleansession true
remote_username lifeboat-bridge
remote_password CHANGE_ME
```

- Keep the bridge one-way (`in`). A two-way bridge would let a returning standby overwrite newer states on the main broker.
- Keep persistence enabled. Without it, a standby that restarts during an outage has no MQTT devices.

## Main broker

Add `acl_file /mosquitto/config/acl` to the main broker's `mosquitto.conf`, and create that file:

```conf
user homeassistant
topic readwrite #

user garage-door
topic readwrite #

user lifeboat-bridge
topic read #
topic deny garage/door/set
```

- List every account. An account without a block in this file loses access.
- Deny the bridge your command topics, such as `garage/door/set` in the example. Otherwise a main broker that hangs and recovers can pass on an outdated command.

## Accounts

Both brokers need the accounts of your devices and of both Home Assistants. The main broker also needs the account `lifeboat-bridge`, with the password set in the standby's `mosquitto.conf`.

## Limitation

A state that changes during an outage reaches the main broker only when the device reports it again.
