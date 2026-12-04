import AppKit
import SwiftUI
import XCTest

@testable import BaseSkiffNative

final class NativeGridTests: XCTestCase {
  @MainActor func testPrimaryKeyProtectionIsSpecificToPersistedRows() {
    let grid = NativeGrid(
      columns: ["id", "payload"], rows: [["id": .int(1)], ["id": .null]],
      editableColumns: ["id", "payload"], onEdit: { _, _, _ in }, protectedColumns: [0: ["id"]])
    let coordinator = grid.makeCoordinator()
    XCTAssertFalse(coordinator.canEdit(row: 0, column: "id"))
    XCTAssertTrue(coordinator.canEdit(row: 1, column: "id"))
    XCTAssertTrue(coordinator.canEdit(row: 0, column: "payload"))
  }
  @MainActor func testDeletedRowsRemainProtectedAndRenderStrikethrough() throws {
    _ = NSApplication.shared
    let grid = NativeGrid(
      columns: ["value"], rows: [["value": .string("old")]], editableColumns: ["value"],
      onEdit: { _, _, _ in }, deletedRows: [0])
    let coordinator = grid.makeCoordinator()
    let table = NSTableView()
    coordinator.table = table
    coordinator.refresh(grid)
    XCTAssertFalse(coordinator.canEdit(row: 0, column: "value"))
    let cell = try XCTUnwrap(
      coordinator.tableView(table, viewFor: table.tableColumns[0], row: 0) as? NSTableCellView)
    XCTAssertEqual(
      cell.textField?.attributedStringValue.attribute(
        .strikethroughStyle, at: 0, effectiveRange: nil) as? Int, NSUnderlineStyle.single.rawValue)
  }
  @MainActor func testSelectionRefreshPreservesMultipleRows() {
    _ = NSApplication.shared
    var selected: Set<Int> = [0, 2]
    let selection = Binding<Set<Int>>(get: { selected }, set: { selected = $0 })
    let grid = NativeGrid(
      columns: ["id"], rows: [["id": .int(1)], ["id": .int(2)], ["id": .int(3)]],
      selectedRows: selection)
    let coordinator = grid.makeCoordinator()
    let table = NSTableView()
    table.dataSource = coordinator
    table.delegate = coordinator
    table.allowsMultipleSelection = true
    coordinator.table = table
    coordinator.refresh(grid)
    XCTAssertEqual(Set(table.selectedRowIndexes), [0, 2])
    coordinator.refresh(grid)
    XCTAssertEqual(Set(table.selectedRowIndexes), [0, 2])
  }
}

extension NativeGridTests {
  @MainActor func testEditingAndNullFollowTheReorderedColumn() throws {
    _ = NSApplication.shared
    let fullValue = String(repeating: "a", count: 5000)
    var edits: [String] = []
    var clearedColumns: [String] = []
    let grid = NativeGrid(
      columns: ["id", "payload"], rows: [["id": .int(42), "payload": .string(fullValue)]],
      editableColumns: ["id", "payload"], onEdit: { _, name, value in
        edits.append(name + "=" + value)
      },
      protectedColumns: [0: ["id"]], onSetNull: { _, name in clearedColumns.append(name) })
    let coordinator = grid.makeCoordinator()
    let table = GridTrackingTable()
    coordinator.table = table
    coordinator.refresh(grid)
    table.moveColumn(1, toColumn: 0)
    XCTAssertEqual(table.tableColumns[0].identifier.rawValue, "payload")

    let cell = try XCTUnwrap(
      coordinator.tableView(table, viewFor: table.tableColumns[0], row: 0) as? NSTableCellView)
    let field = try XCTUnwrap(cell.textField)
    XCTAssertEqual(field.stringValue.count, 2048)
    XCTAssertEqual(field.toolTip?.count, 4096)
    coordinator.controlTextDidBeginEditing(
      Notification(name: NSControl.textDidBeginEditingNotification, object: field))
    XCTAssertTrue(field.stringValue == fullValue)
    field.stringValue = "updated"
    coordinator.controlTextDidEndEditing(
      Notification(name: NSControl.textDidEndEditingNotification, object: field))
    XCTAssertEqual(edits, ["payload=updated"])

    let event = try XCTUnwrap(NSEvent.mouseEvent(
      with: .rightMouseDown, location: .zero, modifierFlags: [], timestamp: 0, windowNumber: 0,
      context: nil, eventNumber: 0, clickCount: 1, pressure: 0))
    let menu = try XCTUnwrap(coordinator.contextMenu(event))
    let setNull = try XCTUnwrap(menu.items.first { $0.title.hasPrefix("Set NULL") })
    let action = try XCTUnwrap(setNull.action)
    XCTAssertTrue(NSApp.sendAction(action, to: setNull.target, from: setNull))
    XCTAssertEqual(clearedColumns, ["payload"])
  }

  @MainActor func testRefreshingAnEditedRowLeavesOtherRowsAndSelectionInPlace() {
    _ = NSApplication.shared
    var selected: Set<Int> = [0, 2]
    let selection = Binding<Set<Int>>(get: { selected }, set: { selected = $0 })
    var grid = NativeGrid(
      columns: ["id", "payload"],
      rows: [["id": .int(1)], ["id": .int(2)], ["id": .int(3)]],
      selectedRows: selection)
    let coordinator = grid.makeCoordinator()
    let table = GridTrackingTable()
    table.dataSource = coordinator
    table.delegate = coordinator
    table.allowsMultipleSelection = true
    coordinator.table = table
    coordinator.refresh(grid)
    let initialReloads = table.fullReloads

    grid.rows[1]["payload"] = .string("changed")
    grid.changedCells = [1: ["payload"]]
    coordinator.refresh(grid)
    XCTAssertEqual(table.fullReloads, initialReloads)
    XCTAssertEqual(table.partialRows, [IndexSet(integer: 1)])
    XCTAssertEqual(table.selectedRowIndexes, IndexSet([0, 2]))

    grid.deletedRows = [0]
    coordinator.refresh(grid)
    XCTAssertEqual(table.fullReloads, initialReloads)
    XCTAssertEqual(table.partialRows.last, IndexSet(integer: 0))
    coordinator.refresh(grid)
    XCTAssertEqual(table.partialRows.count, 2)
  }

  @MainActor func testBinaryCellsMayBeSetNullWithoutTextCoercion() {
    let binary: WireValue = .object(["$type": .string("bytes"), "value": .string("AP8=")])
    let grid = NativeGrid(
      columns: ["payload"], rows: [["payload": binary]], editableColumns: ["payload"],
      onEdit: { _, _, _ in }, onSetNull: { _, _ in })
    let coordinator = grid.makeCoordinator()
    XCTAssertFalse(coordinator.canEdit(row: 0, column: "payload"))
    XCTAssertTrue(coordinator.canSetNull(row: 0, column: "payload"))
  }
}

private final class GridTrackingTable: NSTableView {
  private(set) var fullReloads = 0
  private(set) var partialRows: [IndexSet] = []

  override func reloadData() {
    fullReloads += 1
    super.reloadData()
  }

  override func reloadData(forRowIndexes rowIndexes: IndexSet, columnIndexes: IndexSet) {
    partialRows.append(rowIndexes)
    super.reloadData(forRowIndexes: rowIndexes, columnIndexes: columnIndexes)
  }

  override func row(for view: NSView) -> Int { 0 }
  override func column(for view: NSView) -> Int { 0 }
  override func row(at point: NSPoint) -> Int { 0 }
  override func column(at point: NSPoint) -> Int { 0 }
}
