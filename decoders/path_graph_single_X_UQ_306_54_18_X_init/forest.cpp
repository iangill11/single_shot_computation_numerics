// Solve tree-edge parity in postorder. Anchored readout residuals are separate.
#include <cstddef>
#include <cstdint>
#include <cstring>

extern "C" void complete_forest(
    int shots, int checks, int pitch, int edges, int roots, const int32_t* child,
    const int32_t* parent, const int32_t* root, const uint8_t* residual,
    uint8_t* work, uint8_t* feasible, uint8_t* bits) {
    std::memset(bits, 0, static_cast<size_t>(shots) * pitch);
    for (int i = 0; i < shots; ++i) {
        std::memcpy(work, residual + static_cast<size_t>(i)*checks, checks);
        auto* word = bits + static_cast<size_t>(i)*pitch;
        for (int e = 0; e < edges; ++e) {
            const uint8_t value = work[child[e]];
            work[parent[e]] ^= value;
            word[e>>3] |= value << (e&7);
        }
        uint8_t blocked = 0;
        for (int j = 0; j < roots; ++j) blocked |= work[root[j]];
        feasible[i] = !blocked;
    }
}

#include <algorithm>

extern "C" void partial_residual(
    int shots, int checks, const int32_t* words, const int32_t* columns,
    const uint8_t* graphlike, const int32_t* h_ptr, const int32_t* h_rows,
    const uint8_t* syndrome, uint8_t* residual) {
    std::memcpy(residual, syndrome, static_cast<size_t>(shots)*checks);
    for (int i = 0; i < shots; ++i) {
        uint8_t* row = residual + static_cast<size_t>(i)*checks;
        for (int j = words[i]; j < words[i+1]; ++j) {
            const int col = columns[j];
            if (!graphlike[col])
                for (int k = h_ptr[col]; k < h_ptr[col+1]; ++k) row[h_rows[k]] ^= 1;
        }
    }
}

static constexpr int logical_bytes = 9;
extern "C" void assemble_matching(
    int fits, int checks, int tree_count, int readout_count, int stride,
    const int32_t* chosen, const int32_t* words, const int32_t* columns,
    const uint8_t* graphlike, const int32_t* h_ptr, const int32_t* h_rows,
    const uint8_t* l_cols, const int32_t* tree_edges, const int32_t* readout_edges,
    const uint8_t* tree_bits, const uint8_t* readout_bits, const uint8_t* syndrome,
    int32_t* support, int32_t* lengths, uint8_t* prediction, uint8_t* work) {
    const size_t tree_width = (tree_count + 7) / 8;
    const size_t readout_width = (readout_count + 7) / 8;
    for (int i = 0; i < fits; ++i) {
        const int index = chosen[i];
        int32_t* out = support + static_cast<size_t>(i)*stride;
        int count = 0;
        auto add = [&](int col) {
            if (count < stride) out[count] = col;
            ++count;
        };
        for (int j = words[index]; j < words[index+1]; ++j)
            if (!graphlike[columns[j]]) add(columns[j]);
        auto append = [&](const uint8_t* packed, const int32_t* table, size_t width) {
            for (size_t b = 0; b < width; ++b) {
                unsigned int value = packed[b];
                for (; value; value &= value - 1) add(table[b*8 + __builtin_ctz(value)]);
            }
        };
        append(tree_bits + static_cast<size_t>(index)*tree_width, tree_edges, tree_width);
        append(readout_bits + static_cast<size_t>(i)*readout_width, readout_edges, readout_width);
        if (count > stride) {
            lengths[i] = -1;
            continue;
        }
        std::sort(out, out+count);
        uint8_t* obs = prediction + static_cast<size_t>(index)*logical_bytes;
        std::memset(obs, 0, logical_bytes);
        std::memset(work, 0, checks);
        for (int j = 0; j < count; ++j) {
            const int c = out[j];
            const auto* cl = l_cols + static_cast<size_t>(c)*logical_bytes;
            for (int byte = 0; byte < logical_bytes; ++byte) obs[byte] ^= cl[byte];
            for (int k = h_ptr[c]; k < h_ptr[c+1]; ++k) work[h_rows[k]] ^= 1;
        }
        if (std::memcmp(work, syndrome + static_cast<size_t>(index)*checks, checks)) {
            lengths[i] = -2;
            continue;
        }
        lengths[i] = count;
    }
}
