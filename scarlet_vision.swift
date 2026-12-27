import Foundation
import Vision
import AppKit
import PDFKit

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}

func recognize(_ handler: VNImageRequestHandler) throws -> (String, [String]) {
    let text = VNRecognizeTextRequest()
    text.recognitionLevel = .accurate
    text.usesLanguageCorrection = true
    let labels = VNClassifyImageRequest()
    text.usesCPUOnly = true
    labels.usesCPUOnly = true
    var textError: Error?
    do { try handler.perform([text]) } catch { textError = error }
    do { try handler.perform([labels]) } catch { /* Text recognition may still succeed. */ }
    if let error = textError { throw error }
    let lines = (text.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    let categories = (labels.results ?? []).filter { $0.confidence >= 0.05 }.prefix(8).map {
        "\($0.identifier) (\(Int($0.confidence * 100))%)"
    }
    return (lines.joined(separator: "\n"), Array(categories))
}

guard CommandLine.arguments.count == 2 else { fail("A file is required.") }
let url = URL(fileURLWithPath: CommandLine.arguments[1])
var output: [String: Any] = [:]
do {
    if url.pathExtension.lowercased() == "pdf" {
        guard let pdf = PDFDocument(url: url) else { fail("The PDF could not be opened.") }
        guard !pdf.isLocked else { fail("Password-protected PDFs are not supported.") }
        var pages: [String] = []
        for i in 0..<min(pdf.pageCount, 10) {
            guard let page = pdf.page(at: i) else { continue }
            var text = (page.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty {
                let image = page.thumbnail(of: CGSize(width: 1600, height: 1600), for: .mediaBox)
                if let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) {
                    text = try recognize(VNImageRequestHandler(cgImage: cg, options: [:])).0
                }
            }
            if !text.isEmpty { pages.append("Page \(i + 1)\n\(text)") }
        }
        output = ["text": pages.joined(separator: "\n\n"), "labels": [],
                  "pages": pdf.pageCount, "truncated": pdf.pageCount > 10]
    } else {
        let result = try recognize(VNImageRequestHandler(url: url, options: [:]))
        output = ["text": result.0, "labels": result.1, "truncated": false]
    }
    let data = try JSONSerialization.data(withJSONObject: output)
    FileHandle.standardOutput.write(data)
} catch {
    let error = error as NSError
    fail("On-device analysis failed (\(error.domain) \(error.code)).")
}
