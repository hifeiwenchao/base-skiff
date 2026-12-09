import Foundation

private extension WorkTab {
  func stageCell(_ value: WireValue, row: Int, column: String) {
    rows[row][column] = value
    if originalRows.indices.contains(row) {
      if value == originalRows[row][column] {
        updates[row]?.removeValue(forKey: column)
        if updates[row]?.isEmpty == true { updates.removeValue(forKey: row) }
      } else {
        updates[row, default: [:]][column] = value
      }
    } else {
      inserts[row - originalRows.count][column] = value
    }
  }
}

extension WorkbenchStore {
  func revert(_ tab: WorkTab) {
    guard gridIsIdle(tab) else { return }
    tab.rows = tab.originalRows
    tab.updates = [:]
    tab.deleted = []
    tab.inserts = []
  }
  func edit(_ tab: WorkTab, row: Int, column: String, value: String) {
    guard canEditCell(tab, row: row, column: column) else { return }
    do {
      let old = tab.rows[row][column] ?? .null
      let parsed = try typedColumnValue(
        value, original: old, column: tab.schema.first(where: { text($0["name"]) == column }),
        kind: tab.kind)
      tab.stageCell(parsed, row: row, column: column)
    } catch { report(error) }
  }
  func addRow(_ tab: WorkTab) {
    guard tab.canEdit, gridIsIdle(tab) else { return }
    tab.inserts.append([:])
    tab.rows.append([:])
  }
  func deleteRow(_ tab: WorkTab) {
    guard tab.canEdit, gridIsIdle(tab),
      let row = tab.selected, tab.rows.indices.contains(row)
    else { return }
    if row >= tab.originalRows.count {
      let index = row - tab.originalRows.count
      tab.inserts.remove(at: index)
      tab.rows.remove(at: row)
    } else {
      tab.deleted.insert(row)
      tab.updates.removeValue(forKey: row)
    }
  }
  func setNull(_ tab: WorkTab, row: Int, column: String) {
    guard canEditCell(tab, row: row, column: column) else { return }
    tab.stageCell(.null, row: row, column: column)
  }
  private func canEditCell(_ tab: WorkTab, row: Int, column: String) -> Bool {
    gridIsIdle(tab) && tab.canEdit && tab.rows.indices.contains(row) && !tab.deleted.contains(row)
      && !(tab.originalRows.indices.contains(row) && tab.primaryKeys.contains(column))
  }
  func deleteSelectedRows(_ tab: WorkTab) {
    guard gridIsIdle(tab) else { return }
    let selected =
      tab.selectedRows.isEmpty ? Set(tab.selected.map { [$0] } ?? []) : tab.selectedRows
    for row in selected.sorted(by: >) {
      tab.selected = row
      deleteRow(tab)
    }
    tab.selectedRows = []
    tab.selected = nil
  }
  func commit(_ tab: WorkTab) async {
    guard tab.canEdit, gridIsIdle(tab), tab.pending > 0
    else { return }
    func keys(_ index: Int) -> WireValue {
      .userObject(
        Dictionary(
          uniqueKeysWithValues: tab.primaryKeys.map { ($0, tab.originalRows[index][$0] ?? .null) }))
    }
    let updates = tab.updates.sorted(by: { $0.key < $1.key }).map {
      WireValue.array([keys($0.key), .userObject($0.value)])
    }
    let params = tab.base.merging([
      "table": tab.object, "updates": .array(updates),
      "inserts": .array(tab.inserts.map { .userObject($0) }),
      "deletes": .array(tab.deleted.sorted().map(keys)),
      "originals": .array(
        Set(tab.updates.keys).union(tab.deleted).sorted().map { .userObject(tab.originalRows[$0]) }),
    ]) { _, new in new }
    if await operation(tab, method: "apply_grid_changes", params: params) != nil {
      tab.updates = [:]
      tab.deleted = []
      tab.inserts = []
      await load(tab)
    }
  }
}

func typedValue(_ input: String, like original: WireValue) throws -> WireValue {
  if input == "NULL", original != .string("NULL"), original.string == nil { return .null }
  switch original {
  case .int:
    guard let n = Int64(input) else { throw CocoaError(.formatting) }
    return .int(n)
  case .double:
    guard let n = Double(input), n.isFinite else { throw CocoaError(.formatting) }
    return .double(n)
  case .bool:
    guard ["true", "false", "1", "0"].contains(input.lowercased()) else {
      throw CocoaError(.formatting)
    }
    return .bool(input == "1" || input.lowercased() == "true")
  case .object(let fields):
    if let kind = fields["$type"]?.string,
      ["integer", "decimal", "date", "datetime", "time", "uuid"].contains(kind)
    {
      func matches(_ pattern: String, _ value: String) -> Bool {
        value.range(of: pattern, options: .regularExpression) != nil
      }
      func validDate(_ value: String) -> Bool {
        guard matches(#"^\d{4}-\d{2}-\d{2}$"#, value) else { return false }
        let parser = DateFormatter()
        parser.locale = Locale(identifier: "en_US_POSIX")
        parser.timeZone = TimeZone(secondsFromGMT: 0)
        parser.dateFormat = "yyyy-MM-dd"
        parser.isLenient = false
        guard let date = parser.date(from: value) else { return false }
        return parser.string(from: date) == value
      }
      func validTime(_ value: String) -> Bool {
        matches(
          #"^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,6})?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?$"#,
          value)
      }
      let valid: Bool
      switch kind {
      case "integer": valid = matches(#"^[+-]?\d+$"#, input)
      case "decimal": valid = matches(#"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"#, input)
      case "date": valid = validDate(input)
      case "time": valid = validTime(input)
      case "datetime":
        let parts = input.split(whereSeparator: { $0 == "T" || $0 == " " })
        valid = parts.count == 2 && validDate(String(parts[0])) && validTime(String(parts[1]))
      case "uuid": valid = UUID(uuidString: input) != nil
      default: valid = false
      }
      guard valid else { throw CocoaError(.formatting) }
      var edited = fields
      edited["value"] = .string(input)
      return .object(edited)
    }
    throw NSError(
      domain: "BaseSkiff", code: 1,
      userInfo: [
        NSLocalizedDescriptionKey: "Use the structured value editor for binary or nested values."
      ])
  default: return .string(input)
  }
}

func typedColumnValue(_ input: String, original: WireValue, column: WireValue?, kind: String) throws
  -> WireValue
{
  if original != .null { return try typedValue(input, like: original) }
  let declaration = text(column?["data_type"]).uppercased()
  if input == "NULL" { return .null }
  if declaration.contains("BOOL") { return try typedValue(input, like: .bool(false)) }
  if declaration.contains("INT") {
    guard let value = Int64(input) else {
      return try typedValue(
        input, like: .object(["$type": .string("integer"), "value": .string("0")]))
    }
    return .int(value)
  }
  if ["DECIMAL", "NUMERIC", "NUMBER", "MONEY"].contains(where: declaration.contains) {
    return try typedValue(
      input, like: .object(["$type": .string("decimal"), "value": .string("0")]))
  }
  if ["REAL", "FLOAT", "DOUBLE"].contains(where: declaration.contains) {
    return try typedValue(input, like: .double(0))
  }
  if declaration.contains("DATE") && !declaration.contains("TIME") && kind != "Oracle" {
    return try typedValue(input, like: .object(["$type": .string("date"), "value": .string("")]))
  }
  if declaration.contains("TIME") || declaration == "DATE" && kind == "Oracle" {
    return try typedValue(
      input,
      like: .object([
        "$type": .string(
          declaration.contains("STAMP") || declaration.contains("DATETIME") || kind == "Oracle"
            ? "datetime" : "time"), "value": .string(""),
      ]))
  }
  return .string(input)
}
