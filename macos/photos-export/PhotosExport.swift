import CryptoKit
import Darwin
import Foundation
import Photos

enum ExportError: String, LocalizedError {
    case unauthorized = "Photos access is unavailable. Check Privacy & Security settings."
    case assetUnavailable = "The selected Photos item is unavailable."
    case unsupportedAsset = "This pilot accepts a single unedited photo or video. Paired and edited items are skipped."
    case assetChanged = "The Photos item changed during export. Select it again and retry."
    case invalidFilename = "The original has a filename the archive cannot represent."
    case emptyAsset = "Photos returned an empty original."
    case destinationUnavailable = "Choose a new export directory inside an existing directory."

    var errorDescription: String? { rawValue }
}

struct Original: Equatable {
    let filename: String
    let type: PHAssetResourceType
    let uti: String
    let modificationDate: Date?

    init(_ resource: PHAssetResource, asset: PHAsset) {
        filename = resource.originalFilename
        type = resource.type
        uti = resource.uniformTypeIdentifier
        modificationDate = asset.modificationDate
    }
}

@main
struct PhotosExport {
    static func main() async {
        let args = Array(CommandLine.arguments.dropFirst())
        do {
            switch args.first {
            case "recent" where args.count == 1 || (args.count == 2 && Int(args[1]).map { (1...100).contains($0) } == true):
                try await authorize()
                try showRecent(limit: args.count == 2 ? Int(args[1]) ?? 20 : 20)
            case "export" where args.count == 3 || (args.count == 4 && args[3] == "--allow-icloud"):
                let output = URL(fileURLWithPath: args[2], isDirectory: true).standardizedFileURL
                try await export(id: args[1], output: output, allowNetwork: args.count == 4)
                print("Original exported. Run archive-photos-export to verify and archive it.")
            case "--help", nil:
                print(usage)
            default:
                print(usage)
                exit(2)
            }
        } catch {
            FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
            exit(1)
        }
    }

    static let usage = """
    Photos Archive Exporter
      recent [1–100]
      export ASSET_ID NEW_EXPORT_DIRECTORY [--allow-icloud]
    Supports one unedited photo or video at a time from the Mac’s Photos library.
    """

    static func authorize() async throws {
        var status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        if status == .notDetermined {
            status = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        }
        guard status == .authorized || status == .limited else {
            throw ExportError.unauthorized
        }
    }

    static func showRecent(limit: Int) throws {
        let options = PHFetchOptions()
        options.fetchLimit = limit
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
        let assets = PHAsset.fetchAssets(with: options)
        let date = ISO8601DateFormatter()
        var entries: [[String: Any]] = []
        for index in 0..<assets.count {
            let asset = assets.object(at: index)
            var entry: [String: Any] = ["id": asset.localIdentifier]
            if let resource = try? singleOriginal(asset) {
                entry["filename"] = resource.originalFilename
                entry["eligible"] = true
            } else {
                entry["eligible"] = false
            }
            if let created = asset.creationDate { entry["creation_date"] = date.string(from: created) }
            entries.append(entry)
        }
        let data = try JSONSerialization.data(withJSONObject: entries, options: [.prettyPrinted, .sortedKeys])
        FileHandle.standardOutput.write(data + Data("\n".utf8))
    }

    static func findAsset(_ id: String) throws -> PHAsset {
        guard let asset = PHAsset.fetchAssets(withLocalIdentifiers: [id], options: nil).firstObject else {
            throw ExportError.assetUnavailable
        }
        return asset
    }

    static func singleOriginal(_ asset: PHAsset) throws -> PHAssetResource {
        let resources = PHAssetResource.assetResources(for: asset)
        guard resources.count == 1, let resource = resources.first,
              !asset.mediaSubtypes.contains(.photoLive),
              (asset.mediaType == .image && resource.type == .photo ||
               asset.mediaType == .video && resource.type == .video) else {
            throw ExportError.unsupportedAsset
        }
        return resource
    }

    static func export(id: String, output: URL, allowNetwork: Bool) async throws {
        let files = FileManager.default
        let parent = output.deletingLastPathComponent()
        var isDirectory: ObjCBool = false
        guard output != parent, !files.fileExists(atPath: output.path),
              files.fileExists(atPath: parent.path, isDirectory: &isDirectory), isDirectory.boolValue else {
            throw ExportError.destinationUnavailable
        }
        try await authorize()
        let asset = try findAsset(id)
        let resource = try singleOriginal(asset)
        let original = Original(resource, asset: asset)
        guard !original.filename.isEmpty, original.filename != ".", original.filename != "..",
              !original.filename.contains("/"), !original.filename.contains("\\"),
              !original.filename.contains("\0") else { throw ExportError.invalidFilename }

        let workspace = parent.appendingPathComponent(".photos-export-" + UUID().uuidString)
        try files.createDirectory(at: workspace, withIntermediateDirectories: false,
                                  attributes: [.posixPermissions: 0o700])
        defer { try? files.removeItem(at: workspace) }
        let outputFile = workspace.appendingPathComponent("original")
        let options = PHAssetResourceRequestOptions()
        options.isNetworkAccessAllowed = allowNetwork
        try await PHAssetResourceManager.default().writeData(for: resource, toFile: outputFile, options: options)
        let current = try findAsset(id)
        guard Original(try singleOriginal(current), asset: current) == original else {
            throw ExportError.assetChanged
        }

        let (sha256, bytes) = try checksum(outputFile)
        let assetKey = hex(SHA256.hash(data: Data(id.utf8)))
        var metadata = ["source": "apple-photos", "kind": original.type == .photo ? "photo" : "video",
                        "uti": original.uti]
        if let created = current.creationDate {
            metadata["photos_creation_date"] = ISO8601DateFormatter().string(from: created)
        }
        let manifest: [String: Any] = [
            "schema_version": 1,
            "asset_id": "apple-photos:" + assetKey,
            "metadata": metadata,
            "resources": [["sha256": sha256, "size": bytes, "original_name": original.filename,
                           "role": "original"]],
        ]
        let data = try JSONSerialization.data(withJSONObject: manifest, options: [.sortedKeys])
        try data.write(to: workspace.appendingPathComponent("manifest.json"), options: .withoutOverwriting)
        let result = workspace.path.withCString { source in
            output.path.withCString { destination in renamex_np(source, destination, UInt32(RENAME_EXCL)) }
        }
        if result != 0 { throw ExportError.destinationUnavailable }
    }

    static func checksum(_ url: URL) throws -> (String, Int) {
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        var hasher = SHA256()
        var total = 0
        while let data = try file.read(upToCount: 1024 * 1024), !data.isEmpty {
            total += data.count
            hasher.update(data: data)
        }
        guard total > 0 else { throw ExportError.emptyAsset }
        return (hex(hasher.finalize()), total)
    }

    static func hex(_ digest: SHA256.Digest) -> String {
        digest.map { String(format: "%02x", $0) }.joined()
    }
}
