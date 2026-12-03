# Running one client in several processes

A host application can run several client processes that act as one IEEE
2030.5 client: one certificate, so one LFDI, one EndDevice and one
subscription set at the server, behind one notification address. The
EndDevices the certificate can see are split between the processes, and moved
from one to another when a process stops. This page says what the host
provides, what the library does, and what stays the same when the host
provides nothing.

Everything here is for code that embeds the library. The `py20305` runner
runs one process and uses none of it.

## Split the EndDevices between processes

Give each process's client a device filter. Discovery then walks the
FunctionSetAssignments, DERPrograms and DERControls of only the EndDevices the
filter accepts, so the process holds events for, applies controls to and posts
Responses for only those devices:

```python
from py20305.client import CsipClient
from py20305.client.scope import DeviceSet

mine = DeviceSet(hrefs=["/edev/3", "/edev/4"])   # or lfdis=[...]
client = CsipClient(url, tls=tls, device_filter=mine, own_end_device=False)
```

A filter is any callable that takes an EndDevice href and its LFDI (40
lowercase hex characters) and returns whether this process acts for it.
`DeviceSet` accepts the EndDevices named by href or by LFDI, and the host can
`add` and `discard` entries as it moves devices. The client reads the filter at
each discovery. After adding a device, call `take_over_devices` (see [Move
devices from one process to another](#move-devices-from-one-process-to-another)):
a rediscovery alone does not apply an event that is already running to a
device that joins it.

An EndDevice the filter rejects is not fetched below the EndDeviceList. Its
SubscriptionListLink is still recorded, so a process that does not act for the
client's own EndDevice can still subscribe.

## Give the own-EndDevice work to one process

Some work belongs to the client's own EndDevice rather than to the devices it
acts for. `own_end_device=True` (the default) does all of it; give it to one
process and pass `own_end_device=False` to the rest. The work is:

- renewing the subscriptions, reconciling them with the server's
  SubscriptionList, and checking restored subscriptions at connect;
- renewing the subscriptions it adopts and removing duplicate ones;
- cancelling subscriptions, at rediscovery and at shutdown;
- registering EndDevices and aggregation members (`register_end_device` and
  `register_aggregated_device` raise `RuntimeError` in a process without the
  work), and re-registering the client's own EndDevice after a loss of
  communications;
- the DERCapability, DERSettings and DERStatus PUTs and the MirrorUsagePoint
  posts a `TelemetryCoordinator` makes for the client's own LFDI.

A process without the work still subscribes to the resources it needs that
nobody has subscribed to yet, and records the subscriptions it adopts. Its
subscription manager is set to `maintains_set=False` when it is attached, so
it never renews, cancels or removes a shared subscription, whatever it is
asked to do: `shutdown(unsubscribe=True)` included.

A `TelemetryCoordinator` in each process reports the devices that process acts
for: give it their LFDIs, and use `start_device_telemetry` and
`stop_device_telemetry` as devices move. A site meter mirrored under the
client's own EndDevice is own-EndDevice work too; configure it in the process
that has the work.

## Share the subscription set

The server holds one SubscriptionList for the client's EndDevice. Every
process POSTs to it with the same notificationURI, so the processes have to
agree on what is already subscribed, or each one subscribes to everything again
and the server delivers every notification several times.

Give each process's `SubscriptionManager` the same store:

```python
from py20305.subscription.manager import SubscriptionManager

manager = SubscriptionManager(
    client.http,
    notification_uri,
    store=shared_subscriptions,   # the same store in every process
    unsubscribe_on_close=False,   # a process that stops leaves the set in place
)
client.attach_subscriptions(manager, notification_server)
```

Build every manager with `unsubscribe_on_close=False`. With the default, the
process with the own-EndDevice work DELETEs the whole set when it stops, and
the processes still running lose their subscriptions. To remove the set when
the whole client stops for good, stop the other processes first, then call
`shutdown(unsubscribe=True)` in the process with the own-EndDevice work.

`shared_subscriptions` implements
`py20305.subscription.store.SubscriptionStore`: `get`, `put`, `remove` and
`values` over the subscription records, keyed by subscription href. A record
has the fields of a `SubscriptionManager.to_checkpoint()` entry, and
`subscription_record()` and `subscription_from_record()` convert between the
two, so a database table can hold checkpoint rows.

With a shared store:

- A process that finds an active subscription for a resource makes no POST for
  it, whichever process created it.
- A renewal, a new href from the server, and a cancellation by the server are
  written back to the store, so every process sees them. A renewal is written
  back only if the record is still active when the server answers, so a
  cancellation recorded while the renewal was in flight is kept.
- A cancellation by the server with status 1 stops every process from
  subscribing to that resource again, until a reconnect.
- A notification is classified by the subscription record, whichever process
  received it.
- Only the process with the own-EndDevice work and no device filter cancels a
  subscription during rediscovery. Any other process may not know which
  resources the others need.
- The process with the own-EndDevice work drops, at rediscovery, only the
  records of resources it wants that the server no longer lists, and never a
  record written while it was reading the list.

The calls are synchronous and made from the event loop, so they must return
quickly. The library takes no lock across processes. Looking up a record,
POSTing the subscription and storing the result are separate steps, so two
processes that subscribe to the same resource at the same moment can both
POST. A store that refuses the second record does not prevent this: the
second POST has already reached the server, and refusing the record leaves
that subscription untracked. Connect the processes one at a time. After that,
two processes POST for one resource only when both discover it at the same
moment, as when the server adds a DERProgram that serves EndDevices of both.
If two subscriptions for one resource are created anyway, a server that
applies the renewal rule of IEEE 2030.5 §8.9.3.4 keeps one; with any other
server, notifications for that resource can arrive twice until the extra
subscription expires, and the process with the own-EndDevice work removes it
when it next connects with `adopt_on_connect=True, remove_duplicates=True`.

## Share the event state

Give each process's client the same event state store:

```python
client = CsipClient(url, tls=tls, device_filter=mine, event_state_store=shared_events)
```

`shared_events` implements `py20305.events.shared_state.EventStateStore`. The
client keeps in it, for each EndDevice it acts for:

- a snapshot of the events the device is under: their state, their randomized
  start and duration, whether the control was applied to the device or
  rejected there, whether a higher-priority event superseded it there, and
  whether it was opted out during a loss of communications;
- the DefaultDERControl last applied to the device, and the time a delayed
  default-control fallback after a cancellation is due;
- the loss-of-communications resume boundary, before which recovered events
  are not resumed;
- each Response posted for the device, recorded as it is posted.

It also keeps the randomization offsets of each event on each device (see
[Randomization](#randomization)), so a device moved to another process keeps
the timing it drew. Values are JSON types, so a store can write them to a
database as they are.

The store's concurrency rules are in its docstring. In short: a device's
snapshot has one writer, the process acting for it; `claim_offsets` must be
compare-and-set across processes for each event and device; `record_response`
only appends.

## Randomization

Each device draws its own randomization, as IEEE 2030.5-2023 requires:
§10.2.3.2.2 has the device "randomly select a number in seconds from zero to
the randomizeStart specified for this event", §10.2.3.2.3 does the same for
randomizeDuration, and the purpose stated in §10.2.3.1 is to keep a large
group of devices from acting at the same moment. A client acting for several
EndDevices therefore draws one start offset and one duration offset per event
and device, and each device is dispatched, answered for and fallen back at
its own start and end. The event's state follows its devices: it is ACTIVE
from the first device's start to the last device's end.

The successive-event rule (§10.2.2.3 rule m.1) applies on each device: a later
event starts on a device at the earlier event's effective end on that device.
An event first received after its effective start on a device, with its
specified end still ahead, starts on that device at the current time plus the
absolute value of the device's start offset (rule k). On a device whose
own window has already ended, the event is ignored and answered EXPIRED
(rule j), while the other devices run it.

With a shared event state store, the offsets are claimed per event and device
through `claim_offsets(mrid, device, offsets)`, first writer wins, so a
process that takes a device over uses the offsets the device already drew.
The offsets stored for a successive event are the adjusted ones.

Under a `group_lookup` the EndDevices of a program share one draw: the lookup
dispatches to all of the group's local devices at once.

Each process detects a loss of communications on its own, from its own
requests to the server. The shared state carries what the detection did to a
device (events opted out, the resume boundary), not the detection itself. A
process that takes a device over applies these to that device only: a new
event is skipped as inside the opted-out window only when every device of its
DERProgram came with a boundary after the event's start, and an event opted
out on the incoming device stays running on the devices the process already
had.

## Move devices from one process to another

To move EndDevices from process A to process B:

```python
# In process A
a_devices.discard(hrefs=moving)
await client_a.release_devices(moving)

# In process B, once A has released them
b_devices.add(hrefs=moving)
await client_b.take_over_devices(moving)
```

`release_devices` stops new event work for the devices at once, waits for
work already running for them to finish (an activation, a control write, a
Response), saves their snapshots, forgets the events that concern only them
without posting a Response or writing to a device, and rediscovers without
them. The subscriptions stay as they are. If a snapshot cannot be saved, it
raises and the devices stay with process A; put them back in A's device
filter, or call it again. Call it from host code, not from a dispatcher or
another event callback, which it would wait for.

`take_over_devices` loads the snapshots, rediscovers so the devices' programs
and controls are read from the server again, and then:

- carries on each event the previous process handled, with its timing, and
  posts no Response that was already posted for the device, whether or not a
  snapshot was saved;
- applies a running event to a device that was neither told it started nor
  told it was rejected, as when the previous process stopped in the middle of
  an activation or the device joins a DERProgram whose event already runs in
  process B, and posts the device's ACKNOWLEDGED and ACTIVE Responses;
- carries on an event for the incoming device even when process B holds it
  as superseded on its own devices;
- keeps a device withdrawn from an event's DERProgram withdrawn: the event's
  modes are not registered on it again, and it is not told how the event ends;
- starts the activation and completion timers of the events it loaded,
  after the devices are mapped, so an event due while no process acted for
  the device starts once, on the device; an event whose end passed meanwhile
  is not applied, and a running one completes at once;
- keeps the delay of a default-control fallback that was waiting out a
  cancellation;
- handles a control the server added or changed while no process acted for
  the device, or while the take-over ran: the rediscovery fetches it, and a
  notification that arrives during the rediscovery is left to it.

It returns False, and resumes nothing, when no rediscovery pass that started
after the call completed, when the last pass failed, or when the rediscovery
did not find every device.
Call it again to complete the take-over.

A process that stops without `release_devices`, by crashing, leaves the last
snapshot it saved. Snapshots are saved after each pass over a program's
controls and after each activation and completion, and each Response is
recorded as it is posted, so what can repeat is narrow: a control applied in
the moments before the process stopped can be applied again, never left
unapplied, and a Response posted between its POST returning and its record
being written can be posted again.

Moving devices under a `group_lookup`, which fans one EndDevice out to
several local devices, carries the event state over but does not apply a
running event to devices that never received it.

## Receive notifications in one process, act on them in another

The server sends every notification to the one notificationURI. Run the
listener in one process and hand each notification to a queue:

```python
async def enqueue(body: bytes) -> None:
    await queue.put(body)        # commit it before returning

listener = NotificationServer(host="0.0.0.0", port=10443, tls=tls, forward=enqueue)
```

With `forward` set, the listener checks each notification as before, awaits
`forward(body)`, and answers 201 only after it returns. If it raises, the
listener answers 503, so the server does not take a notification nobody holds
as delivered.

To tell the server when to try again, give the listener a delay in whole
seconds:

```python
listener = NotificationServer(
    host="0.0.0.0", port=10443, tls=tls, forward=enqueue, forward_retry_after=30
)
```

The 503 then carries `Retry-After: 30` (RFC 9110 §10.2.3). Whether and when
the server delivers the notification again is up to the server; IEEE 2030.5
does not require it to honor the header. The value must be a positive whole
number, and the listener refuses any other value when it is built. Without it,
the 503 carries no `Retry-After`.

Each process reads the queue and calls `process_notification`:

```python
acted = await client.process_notification(body)
```

It returns False, and does nothing, for a notification about a resource that
concerns no EndDevice this process acts for (`client.acts_for_resource(href)`
says which do), so the host can deliver every notification to every process.
It raises `ValueError` for a body that is not a Notification, and passes on any
error from acting on it, a failed rediscovery or DERControl fetch included,
so the host can keep the notification and retry; the retry is not skipped as
a duplicate. A
notification that arrives while a rediscovery runs is left to that
rediscovery, except one that reports a resource cancelled, moved or deleted:
that one is matched against the EndDevices the process acted for when the
rediscovery began, so a process never acts on the deletion of another
process's EndDevice.

## Fetch shared programs once

With a device filter, each process walks the FunctionSetAssignments of its own
EndDevices and fetches the DERPrograms they name. A DERProgram that serves
EndDevices in several processes, as a program for a whole feeder does, is then
fetched, polled and subscribed to once per process. To fetch it once, give the
program work to one process and feed the programs to the others.

### The process that fetches the programs

Build it with the FunctionSetAssignments to read, by href:

```python
programs = CsipClient(
    url,
    tls=tls,
    own_end_device=False,
    assignments=["/edev/3/fsa/1", "/edev/4/fsa/1"],
    on_programs_read=publish,
)
```

This process walks no EndDevice. It reads the DeviceCapability and what
discovery reads without EndDevices (Time, SelfDevice, the EndDeviceList for
the SubscriptionListLink), then each FunctionSetAssignments by its href, the
DERProgramList it names, and each DERProgram with its DERControlList,
DefaultDERControl and DERCurveList. A program that several assignments name is
read once. For EndDevices that have no FunctionSetAssignments, give the
DeviceCapability's DERProgramListLink as an assignment.

It polls the programs at the DERProgramList's pollRate (the DeviceCapability's
when the list gives none) and, with a subscription manager attached,
subscribes to each DERProgramList, DERControlList and DefaultDERControl the
server marks subscribable, as a client acting for the EndDevices would. It
applies no control and posts no Response: it holds no EndDevice. It acts on
notifications about its assignments, their DERProgramLists and its programs,
and on no other. It does not read the Pricing function set or the
FunctionSetAssignments' Time resources; the processes that act for the
EndDevices read those.

`on_programs_read` is awaited with the hrefs of the assignments whose
programs the process has just read: after discovery, after each program poll,
after a notification about a program, and after `set_assignments`. Use it to
publish the programs to the other processes. An exception it raises is logged
and the process carries on.

Change the assignments at run time, without a rediscovery:

```python
await programs.set_assignments(new_hrefs)
```

It reads the assignments that are new and the programs they name that it does
not hold yet, subscribes to what is new, and drops the assignments left out
and the programs no remaining assignment names. Programs it already holds are
not read again. The server's removal of a FunctionSetAssignments is seen by
the processes that walk the EndDevices; the host passes it on with
`set_assignments`. A subscription for a program the process stops reading is
left in place until it expires.

A client cannot have both `assignments` and a `device_filter`.

### The processes that act for the EndDevices

Give them the programs through a source:

```python
devices = CsipClient(
    url, tls=tls, device_filter=mine, own_end_device=False, program_source=source
)
```

`source` implements `py20305.client.programs.ProgramSource`: an
`async def programs_for(assignment_href)` that returns the `DerProgramState` of
each DERProgram the FunctionSetAssignments at that href names, in list order,
or None while the programs are not known. For an EndDevice with no
FunctionSetAssignments, the href asked for is the DeviceCapability's
DERProgramListLink. A client built with `assignments` is itself a source, so
in one process `program_source=programs` works as it is. Across processes,
`program_record()` turns a `DerProgramState` into a dict of JSON types (the
resources as IEEE 2030.5 XML text) and `program_from_record()` turns it back.

A process with a source walks its EndDevices and their FunctionSetAssignments
as before, and reads their Time and Pricing resources, but reads no
DERProgramList, DERProgram, DERControlList, DefaultDERControl or DERCurveList.
At discovery and at each program poll it asks the source for the programs of
each FunctionSetAssignments its EndDevices have, and replaces the programs it
holds with the source's copies. Its event processing runs on those copies as
it runs on programs it fetched: supersession, primacy, the DefaultDERControl,
randomization and the Responses it posts follow the same rules. The host
learns which FunctionSetAssignments the processes need from the hrefs they ask
the source for, and passes them on with `set_assignments`.

When the source returns None for a FunctionSetAssignments, the process treats
its DERProgramList as unread: it keeps the programs it held for it and asks
again at the next poll. To pick up a change at once, call `poll_now()` once
the source has it, for example from `on_programs_read`.

A process with a source subscribes to none of the programs' resources, never
suppresses its program poll, and does not act on a notification about a
DERProgramList or DERProgram it takes from the source
(`acts_for_resource` returns False), so the host can still deliver every
notification to every process. When a DERControlList holds more than one page
and a control disappears from it, the process reads the list once from the
server to confirm the removal, as a process that fetched it would.

## Share the request budget

A server can limit how often one client sends requests, and the processes
share that limit. Pass each client a limiter:

```python
client = CsipClient(url, tls=tls, request_limiter=shared_budget)
```

`shared_budget` implements `py20305.client.request_budget.RequestLimiter`: an
`async def acquire()` that returns when one more request may be sent. The
client awaits it before every request to the server, each retry included.
An exception from `acquire` reaches the code that made the request as it was
raised: it is not retried, and it does not count as a failure to reach the
server.

## What the host provides

- **Stores shared by every process.** The subscription store and the event
  state store above.
- **An assignment of EndDevices to processes**, as each process's device
  filter, and one process with the own-EndDevice work. When a process stops,
  the host moves its devices to the others with `release_devices` and
  `take_over_devices`.
- **A notification queue** from the listener to the processes, when the
  listener runs in a process that does not act for every EndDevice.
- **A shared request limiter**, if the server limits the client's request rate.
- **A program source**, if one process fetches the DERPrograms for the others:
  the programs that process reads, passed to the others, and the
  FunctionSetAssignments the others ask for, passed to that process.

## Defaults

With none of these options, a client behaves exactly as it did before:

| Option | Default | Behavior |
|---|---|---|
| `SubscriptionManager(store=...)` | None | Records kept in a dict in the process |
| `SubscriptionManager(maintains_set=...)` | True | This manager renews, reconciles and cancels the set |
| `CsipClient(device_filter=...)` | None | Every EndDevice is walked and acted for |
| `CsipClient(own_end_device=...)` | True | This process does all own-EndDevice work |
| `CsipClient(event_state_store=...)` | None | Event state kept in this process only |
| `NotificationServer(forward=...)` | None | Each notification is processed here, after the 201 |
| `NotificationServer(forward_retry_after=...)` | None | A refused hand-off is answered 503 without `Retry-After` |
| `CsipClient(assignments=...)` | None | DERPrograms are read through the EndDevices |
| `CsipClient(program_source=...)` | None | DERPrograms are read from the server |
| `CsipClient(request_limiter=...)` | None | Requests are sent at once |
