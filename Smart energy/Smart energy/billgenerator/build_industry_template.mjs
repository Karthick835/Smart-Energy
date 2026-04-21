import fs from "node:fs/promises";
import path from "node:path";
import { Workbook, SpreadsheetFile } from "@oai/artifact-tool";

const outputDir = path.resolve("outputs");
const workbook = Workbook.create();

const inputSheet = workbook.worksheets.add("Machine Inputs");
const notesSheet = workbook.worksheets.add("How To Use");

inputSheet.getRange("A1:J5").values = [
  ["AI-Powered Industrial Energy Intelligence Platform", null, null, null, null, null, null, null, null, null],
  ["Machine Name", "Power Rating (kW)", "Operating Hours / Day", "Quantity", "Load Type", "Efficiency Rating", "Peak Share (%)", "Exception Enabled", "Extra Hours", "Selected Days"],
  ["HVAC System", 22, 18, 1, "Constant Load", "Medium", 55, "Yes", 2, "1,7,8,9,10,11"],
  ["CNC Machine", 15, 12, 2, "Variable Load", "Low", 65, "No", 0, ""],
  ["Conveyor Belt", 5, 16, 1, "Constant Load", "High", 60, "No", 0, ""],
];
inputSheet.getRange("A1:J1").merge();
inputSheet.getRange("A1:J1").format = {
  fill: "#12344D",
  font: { color: "#FFFFFF", bold: true, size: 15 },
  horizontalAlignment: "center",
  verticalAlignment: "center"
};
inputSheet.getRange("A2:J2").format = {
  fill: "#0F766E",
  font: { color: "#FFFFFF", bold: true },
  wrapText: true
};
inputSheet.getRange("A:J").format.columnWidthPx = 140;
inputSheet.getRange("A1:J200").format.rowHeightPx = 28;
inputSheet.getRange("E3:E200").dataValidation = {
  rule: {
    type: "list",
    values: ["Constant Load", "Variable Load"]
  }
};
inputSheet.getRange("F3:F200").dataValidation = {
  rule: {
    type: "list",
    values: ["High", "Medium", "Low"]
  }
};
inputSheet.getRange("H3:H200").dataValidation = {
  rule: {
    type: "list",
    values: ["Yes", "No"]
  }
};
inputSheet.freezePanes.freezeRows(2);
inputSheet.showGridLines = false;

const table = inputSheet.tables.add("A2:J5", true, "MachineInputTable");
table.style = "TableStyleMedium2";

notesSheet.getRange("A1:B8").values = [
  ["Instructions", "Details"],
  ["1", "Fill one row per machine or industrial application."],
  ["2", "Selected Days must be comma-separated, for example 1,7,8,9,10,11."],
  ["3", "Peak Share is a percentage between 5 and 95."],
  ["4", "Exception Enabled should be Yes or No."],
  ["5", "Upload the saved CSV version of this sheet into the industry prototype import form."],
  ["6", "Manual entry remains available in the UI if the team prefers not to use sheets."],
  ["7", "The simulation export can be opened in Excel after a run."],
];
notesSheet.getRange("A1:B1").format = {
  fill: "#12344D",
  font: { color: "#FFFFFF", bold: true }
};
notesSheet.getRange("A1:B8").format.columnWidthPx = 220;
notesSheet.showGridLines = false;

await fs.mkdir(outputDir, { recursive: true });

await workbook.inspect({
  kind: "table",
  range: "Machine Inputs!A1:J8",
  include: "values,formulas",
  tableMaxRows: 8,
  tableMaxCols: 10,
});

await workbook.render({ sheetName: "Machine Inputs", range: "A1:J8", scale: 1.5, format: "png" });

const output = await SpreadsheetFile.exportXlsx(workbook);
await output.save(path.join(outputDir, "industry-input-template.xlsx"));
