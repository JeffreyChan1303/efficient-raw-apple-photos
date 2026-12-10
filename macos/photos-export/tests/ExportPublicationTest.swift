import Foundation

enum TestFailure: Error {
    case simulated
    case expectedFailure
    case invalidResult
}

@main
struct ExportPublicationTest {
    static func main() throws {
        let files = FileManager.default
        let root = files.temporaryDirectory
            .appendingPathComponent("photos-export-publication-test-" + UUID().uuidString)
        try files.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? files.removeItem(at: root) }

        func stage(_ name: String) throws -> URL {
            let workspace = root.appendingPathComponent(name)
            try files.createDirectory(at: workspace, withIntermediateDirectories: false)
            try Data("generated original".utf8).write(to: workspace.appendingPathComponent("original"))
            try Data("generated manifest".utf8).write(to: workspace.appendingPathComponent("manifest.json"))
            return workspace
        }

        func checkContents(_ directory: URL) throws {
            let bytes = try String(contentsOf: directory.appendingPathComponent("original"), encoding: .utf8)
            let manifest = try String(contentsOf: directory.appendingPathComponent("manifest.json"), encoding: .utf8)
            guard bytes == "generated original", manifest == "generated manifest" else {
                throw TestFailure.invalidResult
            }
        }

        let destination = root.appendingPathComponent("export")
        let workspace = try stage("success")
        try ExportPublication.publish(workspace: workspace, output: destination)
        try checkContents(destination)
        guard !files.fileExists(atPath: workspace.path) else { throw TestFailure.invalidResult }

        let duplicate = try stage("duplicate")
        try Data("another original".utf8).write(to: duplicate.appendingPathComponent("original"))
        do {
            try ExportPublication.publish(workspace: duplicate, output: destination)
            throw TestFailure.expectedFailure
        } catch ExportPublicationError.destinationExists {
            try checkContents(destination)
            guard files.fileExists(atPath: duplicate.path) else { throw TestFailure.invalidResult }
        }

        let earlyFailure = try stage("early-failure")
        let unpublished = root.appendingPathComponent("unpublished")
        do {
            try ExportPublication.publish(workspace: earlyFailure, output: unpublished, syncFile: { url in
                if url.lastPathComponent == "manifest.json" { throw TestFailure.simulated }
                try ExportPublication.flushFile(url)
            })
            throw TestFailure.expectedFailure
        } catch TestFailure.simulated {
            guard !files.fileExists(atPath: unpublished.path) else { throw TestFailure.invalidResult }
            try checkContents(earlyFailure)
        }

        let lateFailure = try stage("late-failure")
        let uncertain = root.appendingPathComponent("uncertain")
        do {
            try ExportPublication.publish(workspace: lateFailure, output: uncertain, syncDirectory: { url in
                if url == uncertain.deletingLastPathComponent() { throw TestFailure.simulated }
                try ExportPublication.flushDirectory(url)
            })
            throw TestFailure.expectedFailure
        } catch ExportPublicationError.destinationSyncFailed {
            try checkContents(uncertain)
        }

        print("Export publication passed real filesystem and simulated flush checks.")
    }
}
