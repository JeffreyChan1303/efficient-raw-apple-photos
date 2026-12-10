import Darwin
import Foundation

enum ExportPublicationError: LocalizedError {
    case destinationExists
    case destinationSyncFailed(Error)

    var errorDescription: String? {
        switch self {
        case .destinationExists:
            return "The export destination already exists."
        case .destinationSyncFailed(let error):
            return "The export directory was created, but its disk sync failed. Verify it before use. "
                + error.localizedDescription
        }
    }
}

enum ExportPublication {
    static func publish(
        workspace: URL,
        output: URL,
        syncFile: (URL) throws -> Void = flushFile,
        syncDirectory: (URL) throws -> Void = flushDirectory
    ) throws {
        try syncFile(workspace.appendingPathComponent("original"))
        try syncFile(workspace.appendingPathComponent("manifest.json"))
        try syncDirectory(workspace)
        let result = workspace.path.withCString { source in
            output.path.withCString { destination in renamex_np(source, destination, UInt32(RENAME_EXCL)) }
        }
        if result != 0 {
            let failure = currentError()
            if failure.code == .EEXIST { throw ExportPublicationError.destinationExists }
            throw failure
        }
        do {
            try syncDirectory(output.deletingLastPathComponent())
        } catch {
            throw ExportPublicationError.destinationSyncFailed(error)
        }
    }

    static func flushFile(_ url: URL) throws {
        let descriptor = url.path.withCString { open($0, O_RDONLY | O_NOFOLLOW | O_NONBLOCK) }
        guard descriptor >= 0 else { throw currentError() }
        defer { close(descriptor) }
        var info = stat()
        guard fstat(descriptor, &info) == 0 else { throw currentError() }
        guard info.st_mode & S_IFMT == S_IFREG else { throw POSIXError(.EINVAL) }
        guard fcntl(descriptor, F_FULLFSYNC) == 0 else { throw currentError() }
    }

    static func flushDirectory(_ url: URL) throws {
        let descriptor = url.path.withCString { open($0, O_RDONLY | O_NOFOLLOW | O_DIRECTORY) }
        guard descriptor >= 0 else { throw currentError() }
        defer { close(descriptor) }
        guard fsync(descriptor) == 0 else { throw currentError() }
    }

    private static func currentError() -> POSIXError {
        POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
}
