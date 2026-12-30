// Reads events from the macOS calendar store (EventKit) and prints them as
// JSON for slack-triage-calendar-local.jq. Used by services.slack-triage when
// speech.calendar.source = "local", in place of a model call through the
// calendar connector.
//
//   swift slack-triage-calendar-local.swift list
//       the titles of the calendars the store holds, one per line
//   swift slack-triage-calendar-local.swift events <from> <to> [calendar title ...]
//       {"events": [...]} for events overlapping the RFC 3339 range, from the
//       named calendars (all of them when none is named)
//
// The first run asks for access to Calendars (System Settings > Privacy &
// Security > Calendars). Without it, this exits 2 and prints nothing.
import EventKit
import Foundation

func fail(_ message: String, _ code: Int32) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(code)
}

let args = Array(CommandLine.arguments.dropFirst())
let store = EKEventStore()

let asked = DispatchSemaphore(value: 0)
if #available(macOS 14.0, *) {
    store.requestFullAccessToEvents { _, _ in asked.signal() }
} else {
    store.requestAccess(to: .event) { _, _ in asked.signal() }
}
asked.wait()
let status = EKEventStore.authorizationStatus(for: .event)
var allowed = status == .authorized
if #available(macOS 14.0, *) {
    allowed = allowed || status == .fullAccess
}
if !allowed {
    fail("calendar: no access to Calendars for this program (Privacy & Security > Calendars)", 2)
}

let calendars = store.calendars(for: .event)

if args.first == "list" {
    for title in Set(calendars.map { $0.title }).sorted() {
        print(title)
    }
    exit(0)
}

guard args.count >= 3, args[0] == "events" else {
    fail("usage: list | events <from> <to> [calendar title ...]", 64)
}
let parser = ISO8601DateFormatter()
guard let from = parser.date(from: args[1]), let to = parser.date(from: args[2]) else {
    fail("calendar: <from> and <to> must be RFC 3339 times", 64)
}
let wanted = Set(args.dropFirst(3))
let chosen = wanted.isEmpty ? calendars : calendars.filter { wanted.contains($0.title) }
if chosen.isEmpty {
    fail("calendar: none of the named calendars exist; run with `list` to see the titles", 3)
}

let out = ISO8601DateFormatter()
out.timeZone = TimeZone.current
out.formatOptions = [.withInternetDateTime]

var events: [[String: Any]] = []
for event in store.events(matching: store.predicateForEvents(withStart: from, end: to, calendars: chosen)) {
    // Rooms and resources are invited too; only people count.
    let people = (event.attendees ?? []).filter {
        $0.participantType == .person || $0.participantType == .unknown
    }
    let me = people.first { $0.isCurrentUser }
    events.append([
        "title": event.title ?? "",
        "start": out.string(from: event.startDate),
        "end": out.string(from: event.endDate),
        "all_day": event.isAllDay,
        "cancelled": event.status == .canceled,
        "declined": me?.participantStatus == .declined,
        "others": people.filter { !$0.isCurrentUser }.count,
        "calendar": event.calendar.title,
    ])
}

let json = try JSONSerialization.data(withJSONObject: ["events": events], options: [.sortedKeys])
FileHandle.standardOutput.write(json)
print("")
