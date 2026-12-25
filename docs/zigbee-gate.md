# Zigbee gate

The [Zigbee takeover](../README.md#zigbee) works without the setup on this page. A gate in front of the radio additionally makes sure that only one server is connected at a time. Lifeboat needs no setting for it.

A gate is worth the effort in two cases:

- **The radio accepts several connections at once.** Two servers that use it at the same time interrupt each other. Without a gate, this can happen if the main server is running but a network fault separates it from the standby, while both still reach the router and the radio. The standby can then take the radio from it up to three times before it stops trying. A gate refuses the standby as long as the main server is connected.
- **The radio accepts only one connection and is slow to notice that a server is gone.** After a power failure of the main server, such a radio can refuse the standby for a while. A gate notices within 30 seconds.

The gate is HAProxy on a machine that stays up without the main server, such as the router. It must not run on the main server. Zigbee then also depends on that machine: while it restarts, Zigbee does not work.

The configuration was tested in containers with HAProxy 3.2 and a simulated radio, but not yet with a real one. In these tests, a second connection was always refused, a server that lost power was dropped within 27 seconds, and the standby was dropped within 2 seconds of the main server's return.

In the examples, `192.0.2.1` is HAProxy, `192.0.2.10` the main server, `192.0.2.20` the standby and `192.0.2.30` the radio. `6638` is the port of the radio, the number at the end of its `socket://` address.

## HAProxy

`haproxy.cfg`:

```haproxy
global
  hard-stop-after 1s

listen zigbee
  mode tcp
  bind 192.0.2.1:6638 thread 1 tcp-ut 12s
  # Only the two servers may connect, and only one at a time.
  tcp-request connection reject unless { src 192.0.2.10 192.0.2.20 }
  tcp-request connection reject if { fe_conn gt 1 }
  # Drops a server that is gone without closing its connection.
  option clitcpka
  clitcpka-idle 5s
  clitcpka-intvl 3s
  timeout client 1h
  timeout server 1h
  timeout client-fin 500ms
  timeout server-fin 500ms
  timeout connect 200ms
  retries 1
  # All three are the radio. main_web only watches the main server's web port, and drops the standby when it answers again.
  use-server main if { src 192.0.2.10 }
  use-server standby if { src 192.0.2.20 }
  server main 192.0.2.30:6638
  server main_web 192.0.2.30:6638 check addr 192.0.2.10:8123 inter 2s fall 3 rise 1 on-marked-up shutdown-backup-sessions
  server standby 192.0.2.30:6638 backup
```

- If you also use HAProxy for [MQTT failover](mqtt-failover.md), put `global` before its `defaults` section and `listen zigbee` after it.
- If a server has more than one address, for example for cable and Wi-Fi, enter the one from which it connects.
- Keep `thread 1`. Without it, HAProxy sometimes refuses a connection although the radio is free.
- `timeout connect` has to be longer than the radio takes to answer. The radio this was measured with answers in 7 ms, 135 ms at most. If yours is slower, raise the value, but keep it below 250 ms. HAProxy tries twice, and if that takes too long, Lifeboat mistakes a radio that is switched off for a lost connection and stops trying after three attempts.
- After a change, restart HAProxy instead of reloading it. For about a second after a reload, both servers can be connected. `hard-stop-after` keeps that from lasting longer. It applies to everything in the file.

## Switching to the gate

1. If the radio only accepts connections from certain addresses, add the address of HAProxy.
2. Start HAProxy with the configuration above.
3. On the main server, open **Settings > Connectivity > Zigbee** and choose **Migrate** next to **Migrate adapter**. Confirm that ZHA will be stopped. Zigbee does not work until you have finished this step. Select **Change the current adapter's settings**. Under **Serial device path**, choose **Enter manually** and enter `socket://192.0.2.1:6638`. When asked about the migration, select **Migrate manually**, then **Keep adapter network settings**.
4. If the radio has a list of allowed addresses, remove the two servers from it, so that nothing can go around the gate.
5. Home Assistant may now discover the radio at its own address, because ZHA only knows that of the gate, and offer to add it under **Settings > Devices & services**, on both servers. Choose **Ignore** on both. If you add it, ZHA connects to the radio directly and goes around the gate.
6. Lifeboat gives the standby the new address by itself. [Test the takeover](../README.md#test-the-takeover) again, because an earlier test does not count for a new address.
