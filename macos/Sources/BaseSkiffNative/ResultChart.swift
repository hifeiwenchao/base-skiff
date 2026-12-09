import Charts
import SwiftUI

struct ResultChart: View {
  @ObservedObject var store: WorkbenchStore
  @ObservedObject var tab: WorkTab
  @Environment(\.dismiss) private var dismiss
  @State private var x = ""
  @State private var y = ""
  @State private var group: String?
  @State private var bars = false

  struct Point: Identifiable {
    struct Key: Hashable { let label: String; let series: String }
    var id: Key
    var value: Double
  }
  private func metric(_ raw: WireValue?) -> Double? {
    guard let raw else { return nil }
    let number: Double?
    switch raw {
    case .int(let value): number = Double(value)
    case .double(let value): number = value
    case .string(let text): number = Double(text.trimmingCharacters(in: .whitespacesAndNewlines))
    case .object(let value) where ["decimal", "integer", "float"].contains(value["$type"]?.string ?? ""):
      number = Double(value["value"]?.string ?? "")
    default: return nil
    }
    guard let number, number.isFinite else { return nil }
    return number
  }
  private var numericColumns: [String] {
    tab.columns.filter { column in tab.rows.contains { metric($0[column]) != nil } }
  }
  private var points: [Point] {
    var order: [Point.Key] = []
    var totals: [Point.Key: Double] = [:]
    for row in tab.rows {
      guard let value = metric(row[y]) else { continue }
      let key = Point.Key(label: row[x]?.displayText ?? "NULL", series: group.map {row[$0]?.displayText ?? "NULL"} ?? y)
      if totals[key] == nil { order.append(key) }
      totals[key, default: 0] += value
    }
    return order.compactMap { key in
      guard let value = totals[key], value.isFinite else { return nil }
      return Point(id: key, value: value)
    }
  }
  var body: some View {
    VStack(alignment: .leading) {
      Text(store.t("当前结果图表", "Displayed result chart")).font(.title2)
      HStack {
        Picker(store.t("横轴", "X axis"), selection: $x) { ForEach(tab.columns, id: \.self) { Text($0).tag($0) } }
        Picker(store.t("数值", "Metric"), selection: $y) { ForEach(numericColumns, id: \.self) { Text($0).tag($0) } }
        Picker(store.t("分组", "Group"), selection: $group) {
          Text(store.t("无", "None")).tag(nil as String?)
          ForEach(tab.columns, id: \.self) { Text($0).tag(Optional($0)) }
        }
        Picker("", selection: $bars) {
          Text(store.t("折线图", "Line")).tag(false)
          Text(store.t("柱状图", "Bar")).tag(true)
        }
      }
      let data = points
      if data.isEmpty {
        Text(store.t("当前结果没有可绘制的数值", "No numeric values in this result"))
        Spacer()
      } else {
        Chart(data) { point in
          if bars {
            BarMark(x: .value(x, point.id.label), y: .value(y, point.value))
              .foregroundStyle(by: .value("Series", point.id.series))
              .position(by: .value("Series", point.id.series))
          } else {
            LineMark(x: .value(x, point.id.label), y: .value(y, point.value))
              .symbol(.circle).foregroundStyle(by: .value("Series", point.id.series))
          }
        }
      }
      Button(store.t("关闭", "Close")) { dismiss() }
    }.padding(20).frame(minWidth: 720, minHeight: 440)
    .onAppear {
      x = tab.columns.first ?? ""
      y = numericColumns.first ?? ""
    }
  }
}
