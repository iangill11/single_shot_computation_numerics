// A pair query returns the first index i with q XOR keys[i] in the map.
// Repeated map keys use the grade of their last occurrence.
// In the native X bank each primitive has at most one flag. A four-primitive
// history with at most two flags splits into a zero-flag pair and a pair
// carrying its flags. The recovery bound gives matching pairs the same grade.
#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <unordered_map>
#include <vector>

using Key = std::array<uint64_t, 4>;

struct Hash {
    size_t operator()(const Key &key) const {
        uint64_t result = 0;
        for (auto word : key) {
            word ^= word >> 30;
            word *= 0xbf58476d1ce4e5b9ULL;
            word ^= word >> 27;
            word *= 0x94d049bb133111ebULL;
            word ^= word >> 31;
            result ^= word + 0x9e3779b97f4a7c15ULL +
                      (result << 6) + (result >> 2);
        }
        return result;
    }
};

Key xor_keys(const Key &left, const Key &right) {
    return {left[0] ^ right[0], left[1] ^ right[1],
            left[2] ^ right[2], left[3] ^ right[3]};
}

Key flags(const Key &key, int bits) {
    Key result{};
    for (int bit = bits; bit < 256; ++bit) {
        if ((key[bit / 64] >> (bit % 64)) & 1) {
            result[bit / 64] |= 1ULL << (bit % 64);
        }
    }
    return result;
}

int flag_weight(const Key &key) {
    int result = 0;
    for (auto word : key) {
        result += __builtin_popcountll(word);
    }
    return result;
}

struct Entry {
    uint64_t first_index;
    uint8_t last_grade;
};

struct Bucket {
    Key flag;
    // First occurrences only, in increasing original input-index order.
    std::vector<uint64_t> indices;
};

struct Index {
    int syndrome_bits;
    bool balanced_x = false;
    std::vector<Key> keys;
    std::vector<uint8_t> grades;
    std::unordered_map<Key, Entry, Hash> map;
    std::unordered_map<Key, size_t, Hash> bucket_by_flag;
    // Buckets are ordered by their first original input index.
    std::vector<Bucket> buckets;
};

extern "C" void *create_index(uint64_t count, const uint64_t *keys,
                              const uint8_t *grades, int bits) {
    auto *index = new Index;
    index->syndrome_bits = bits;
    index->keys.reserve(count);
    index->grades.reserve(count);
    index->map.reserve(count * 1.3);
    bool consistent_grades = true;
    int maximum_flag_weight = 0;
    for (uint64_t input_index = 0; input_index < count; ++input_index) {
        Key key;
        for (int word = 0; word < 4; ++word) {
            key[word] = keys[4 * input_index + word];
        }
        index->keys.push_back(key);
        index->grades.push_back(grades[input_index]);
        auto inserted = index->map.emplace(
            key, Entry{input_index, grades[input_index]});
        if (!inserted.second) {
            // Repeated keys retain the last grade in input order.
            consistent_grades &= inserted.first->second.last_grade == grades[input_index];
            inserted.first->second.last_grade = grades[input_index];
            continue;
        }
        if (bits) {
            const auto flag = flags(key, bits);
            maximum_flag_weight = std::max(maximum_flag_weight, flag_weight(flag));
            const auto bucket_id = index->buckets.size();
            auto bucket = index->bucket_by_flag.emplace(flag, bucket_id);
            if (bucket.second) {
                index->buckets.push_back(Bucket{flag, {}});
            }
            index->buckets[bucket.first->second].indices.push_back(input_index);
        }
    }
    // The balanced lookup applies to the 120-bit X index. The 117-bit Z index uses ordered lookup.
    index->balanced_x = bits == 120 && maximum_flag_weight <= 2 && consistent_grades;
    return index;
}

extern "C" void destroy_index(void *raw) {
    delete static_cast<Index *>(raw);
}

extern "C" int lookup(void *raw, const uint64_t *query, bool direct) {
    const auto &index = *static_cast<Index *>(raw);
    Key q;
    for (int word = 0; word < 4; ++word) {
        q[word] = query[word];
    }
    if (direct) {
        auto found = index.map.find(q);
        if (found != index.map.end()) {
            return found->second.last_grade;
        }
    }

    if (index.balanced_x) {
        const auto query_flag = flags(q, index.syndrome_bits);
        if (flag_weight(query_flag) <= 2) {
            const auto zero = index.bucket_by_flag.find(Key{});
            const auto same = index.bucket_by_flag.find(query_flag);
            if (zero == index.bucket_by_flag.end() ||
                same == index.bucket_by_flag.end()) {
                return -1;
            }
            const auto &left = index.buckets[zero->second].indices;
            const auto &right = index.buckets[same->second].indices;
            const auto &smaller = left.size() <= right.size() ? left : right;
            for (auto input_index : smaller) {
                const auto mate = index.map.find(xor_keys(q, index.keys[input_index]));
                if (mate != index.map.end()) {
                    return index.grades[input_index] ^ mate->second.last_grade;
                }
            }
            return -1;
        }
    }

    const uint64_t absent = index.keys.size();
    uint64_t best = absent;
    if (!index.syndrome_bits) {
        // Scan in input order when the key has no flag suffix.
        for (uint64_t input_index = 0; input_index < absent; ++input_index) {
            if (index.map.find(xor_keys(q, index.keys[input_index])) !=
                index.map.end()) {
                best = input_index;
                break;
            }
        }
    } else {
        const auto query_flag = flags(q, index.syndrome_bits);
        for (size_t left_id = 0; left_id < index.buckets.size(); ++left_id) {
            const auto &left = index.buckets[left_id];
            // possible original index is this bucket's first index.  The
            // remaining buckets have no smaller first indices.
            if (left.indices.front() >= best) {
                break;
            }
            auto partner = index.bucket_by_flag.find(
                xor_keys(query_flag, left.flag));
            if (partner == index.bucket_by_flag.end() ||
                partner->second < left_id) {
                continue;
            }
            const auto &right = index.buckets[partner->second];
            if (left_id == partner->second) {
                // Both ends are in this bucket.  Its first matching input
                // is its smallest candidate index.
                for (auto input_index : left.indices) {
                    if (input_index >= best) {
                        break;
                    }
                    if (index.map.find(xor_keys(q, index.keys[input_index])) !=
                        index.map.end()) {
                        best = input_index;
                        break;
                    }
                }
            } else {
                const auto &smaller = left.indices.size() <= right.indices.size()
                                          ? left.indices
                                          : right.indices;
                for (auto input_index : smaller) {
                    auto found = index.map.find(
                        xor_keys(q, index.keys[input_index]));
                    if (found != index.map.end()) {
                        best = std::min(best, std::min(
                            input_index, found->second.first_index));
                    }
                    // Do not skip or stop at input_index >= best: its mate
                    // in the other bucket can precede the current best.
                }
            }
            if (best == 0) {
                break;
            }
        }
    }
    if (best == absent) {
        return -1;
    }
    // Use the selected input and the last stored grade of its mate.
    const auto mate = index.map.find(xor_keys(q, index.keys[best]));
    return index.grades[best] ^ mate->second.last_grade;
}
