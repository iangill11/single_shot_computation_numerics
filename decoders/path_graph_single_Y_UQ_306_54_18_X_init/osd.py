"""Exact retained-eight OSD1: row-leftmost block GJ plus safe cost bound.

Stable reliability order,
greedy-column-equivalent row Gauss-Jordan elimination, ascending basis-bit float64 summation, strict
per-class improvement, and cost/first-enumeration-index tie selection.
Logical labels require at most64 retained outputs. No automatic acceptance.
"""
import numpy as np
from numba import njit, types
from numba.typed import Dict
from numba.cpython.unsafe.numbers import leading_zeros, trailing_zeros


@njit(cache=True, fastmath=False, inline="always")
def _high_bit(word):
    return 63-int(leading_zeros(word))


@njit(cache=True, fastmath=False, inline="always")
def _pivot(value, high):
    for block in range(high, -1, -1):
        if value[block] != 0:
            return block * 64 + _high_bit(value[block])
    return -1


@njit(cache=True, fastmath=False, inline="always")
def _delta(coeff, weights, rank):
    total = 0.0
    for block in range(len(coeff)):
        value = coeff[block]
        if value == 0:
            continue
        while value:
            bit = int(trailing_zeros(value))
            total += weights[block*64 + bit]
            value &= value-np.uint64(1)
    return total


@njit(cache=True, fastmath=False, nogil=True)
def _enumerate(column_bits, logical_words, target, hard, channel_weights, order, m):
    n, blocks = column_bits.shape
    coeff_blocks = (m + 63) // 64
    bv = np.zeros((m, blocks), np.uint64)
    be = np.zeros((m, coeff_blocks), np.uint64)
    bl = np.zeros(m, np.uint64)
    occupied = np.zeros(m, np.bool_)
    is_basis = np.zeros(n, np.bool_)
    columns = np.empty(m, np.int64)
    representations = np.zeros((n, coeff_blocks), np.uint64)
    labels = np.zeros(n, np.uint64)
    value = np.empty(blocks, np.uint64)
    expression = np.empty(coeff_blocks, np.uint64)
    rank = 0
    for raw in order:
        c = int(raw)
        value[:] = column_bits[c]
        expression[:] = 0
        label = np.uint64(0)
        pivot = _pivot(value, blocks-1)
        while pivot >= 0:
            if not occupied[pivot]:
                expression[rank//64] ^= np.uint64(1) << np.uint64(rank%64)
                label ^= logical_words[c]
                occupied[pivot] = True
                bv[pivot] = value
                be[pivot] = expression
                bl[pivot] = label
                columns[rank] = c
                is_basis[c] = True
                rank += 1
                break
            for j in range(blocks):
                value[j] ^= bv[pivot, j]
            for j in range(coeff_blocks):
                expression[j] ^= be[pivot, j]
            label ^= bl[pivot]
            pivot = _pivot(value, pivot//64)
        representations[c] = expression
        labels[c] = label

    value[:] = target
    for c in range(n):
        if hard[c]:
            for j in range(blocks):
                value[j] ^= column_bits[c, j]
    coefficients = np.zeros(coeff_blocks, np.uint64)
    logical = np.uint64(0)
    pivot = _pivot(value, blocks-1)
    while pivot >= 0:
        if not occupied[pivot]:
            raise ValueError("Residual outside H image")
        for j in range(blocks):
            value[j] ^= bv[pivot, j]
        for j in range(coeff_blocks):
            coefficients[j] ^= be[pivot, j]
        logical ^= bl[pivot]
        pivot = _pivot(value, pivot//64)
    signed = np.empty(n, np.float64)
    for c in range(n):
        signed[c] = -channel_weights[c] if hard[c] else channel_weights[c]
    bw = np.empty(rank, np.float64)
    for j in range(rank):
        bw[j] = signed[columns[j]]
    class_index = Dict.empty(key_type=types.uint64, value_type=types.int64)
    clabel = np.empty(n+1, np.uint64)
    ccost = np.empty(n+1, np.float64)
    cenum = np.empty(n+1, np.int64)
    cnonbasis = np.empty(n+1, np.int64)
    clabel[0] = logical
    ccost[0] = _delta(coefficients, bw, rank)
    cenum[0], cnonbasis[0] = 0, -1
    class_index[logical] = 0
    nclasses, count = 1, 0
    for raw in order:
        c = int(raw)
        if is_basis[c]:
            continue
        count += 1
        for j in range(coeff_blocks):
            expression[j] = coefficients[j] ^ representations[c, j]
        label = logical ^ labels[c] ^ logical_words[c]
        cost = signed[c] + _delta(expression, bw, rank)
        if label not in class_index:
            k = nclasses
            class_index[label] = k
            clabel[k], ccost[k], cenum[k], cnonbasis[k] = label, cost, count, c
            nclasses += 1
        else:
            k = class_index[label]
            if cost < ccost[k]:
                ccost[k], cenum[k], cnonbasis[k] = cost, count, c
    return columns[:rank], representations, coefficients, clabel[:nclasses], ccost[:nclasses], cenum[:nclasses], cnonbasis[:nclasses], count


from numba.core.extending import intrinsic


@intrinsic
def _popcount(typingctx, value):
    if not isinstance(value, types.Integer):
        raise TypeError("Integer popcount only")
    def codegen(context, builder, signature, arguments):
        return builder.ctpop(arguments[0])
    return value(value), codegen


@njit(cache=True, fastmath=False, nogil=True)
def _prepare_permuted_rows(column_bits, logical_words, order, m):
    n=len(column_bits)
    packed=np.zeros((m+64,(n+1+63)//64),np.uint64)
    for position in range(n):
        c=order[position]
        cb,cm=position//64,np.uint64(1)<<np.uint64(position%64)
        for b in range(column_bits.shape[1]):
            value=column_bits[c,b]
            while value:
                bit=int(trailing_zeros(value))
                packed[b*64+bit,cb] |= cm
                value &= value-np.uint64(1)
        value=logical_words[c]
        while value:
            bit=int(trailing_zeros(value))
            packed[m+bit,cb] |= cm
            value &= value-np.uint64(1)
    return packed


@njit(cache=True, fastmath=False, inline="always")
def _transpose64(a):
    # Exact little-endian bit transpose, six butterfly stages.
    shift = 32
    mask = np.uint64(0x00000000ffffffff)
    while shift:
        for lower in range(0,64,2*shift):
            for i in range(lower,lower+shift):
                value = ((a[i] >> np.uint64(shift)) ^ a[i+shift]) & mask
                a[i] ^= value << np.uint64(shift)
                a[i+shift] ^= value
        shift //= 2
        if shift:
            mask ^= mask << np.uint64(shift)


@njit(cache=True, fastmath=False, nogil=True)
def _basis_rows(column_bits, logical_words, target, hard, order, m, original_rows):
    n, blocks = column_bits.shape
    coeff_blocks = (m+63)//64
    rows = _prepare_permuted_rows(column_bits,logical_words,order,m)
    rowblocks = rows.shape[1]
    residual = target.copy()
    for c in range(n):
        if hard[c]:
            for j in range(blocks):
                residual[j] ^= column_bits[c,j]
    augblock, augmask = n//64, np.uint64(1) << np.uint64(n%64)
    for r in range(m):
        if residual[r//64] & (np.uint64(1) << np.uint64(r%64)):
            rows[r,augblock] |= augmask
    columns = np.empty(m,np.int64)
    is_basis = np.zeros(n,np.bool_)
    table = np.empty((256,rowblocks),np.uint64)
    rank = 0
    while rank<m:
        start = rank
        while rank<min(start+8,m):
            found, c = -1, -1
            # Each remaining row is reduced by this <=8 pivot block, then
            # supplies its leftmost nonzero column in reliability order.
            # Canonical RREF pivot SET is independent of row order. Creation
            # order is sorted after elimination to recover greedy basis order.
            for r in range(rank,m):
                for j in range(start,rank):
                    cp=columns[j]
                    if rows[r,cp//64] & (np.uint64(1) << np.uint64(cp%64)):
                        for b in range(rowblocks):
                            rows[r,b] ^= rows[j,b]
                for b in range((n+63)//64):
                    value=rows[r,b]
                    if b == n//64:
                        value &= (np.uint64(1)<<np.uint64(n%64))-np.uint64(1)
                    if value:
                        c=b*64+int(trailing_zeros(value))
                        found=r
                        break
                if found>=0:
                    break
            if found<0:
                break
            if found != rank:
                for b in range(rowblocks):
                    temp=rows[rank,b]
                    rows[rank,b]=rows[found,b]
                    rows[found,b]=temp
            columns[rank]=c
            is_basis[order[c]]=True
            rank += 1
        count = rank-start
        if count == 0:
            break
        # Make this <=8 pivot block identity before the full row-table pass.
        for r in range(rank-2,start-1,-1):
            for j in range(r+1,rank):
                c=columns[j]
                if rows[r,c//64] & (np.uint64(1) << np.uint64(c%64)):
                    for b in range(rowblocks):
                        rows[r,b] ^= rows[j,b]
        table[0,:]=0
        for pattern in range(1,1<<count):
            low = int(trailing_zeros(np.uint64(pattern)))
            previous = pattern ^ (1<<low)
            for b in range(rowblocks):
                table[pattern,b] = table[previous,b] ^ rows[start+low,b]
        for r in range(m+64):
            if start <= r < rank:
                continue
            pattern = 0
            for j in range(count):
                c=columns[start+j]
                if rows[r,c//64] & (np.uint64(1) << np.uint64(c%64)):
                    pattern |= 1<<j
            if pattern:
                for b in range(rowblocks):
                    rows[r,b] ^= table[pattern,b]
    for r in range(rank,m):
        if rows[r,augblock] & augmask:
            raise ValueError("Residual outside H image")
    sorted_rows = np.argsort(columns[:rank])
    sorted_columns = np.empty(rank,np.int64)
    coefficients=np.zeros(coeff_blocks,np.uint64)
    for r in range(rank):
        sorted_columns[r]=order[columns[sorted_rows[r]]]
        if rows[sorted_rows[r],augblock] & augmask:
            coefficients[r//64] |= np.uint64(1) << np.uint64(r%64)
    logical=np.uint64(0)
    for j in range(64):
        if rows[m+j,augblock] & augmask:
            logical |= np.uint64(1) << np.uint64(j)
    representations=np.zeros((n,coeff_blocks),np.uint64)
    labels=np.empty(n,np.uint64)
    work=np.empty(64,np.uint64)
    for rb in range((rank+63)//64):
        for cb in range((n+63)//64):
            for j in range(64):
                r=rb*64+j
                work[j]=rows[sorted_rows[r],cb] if r<rank else np.uint64(0)
            _transpose64(work)
            for j in range(min(64,n-cb*64)):
                representations[order[cb*64+j],rb]=work[j]
    for cb in range((n+63)//64):
        for j in range(64):
            work[j]=rows[m+j,cb]
        _transpose64(work)
        for j in range(min(64,n-cb*64)):
            c=order[cb*64+j]
            labels[c]=logical_words[c] ^ work[j]
    return sorted_columns,is_basis,representations,coefficients,logical,labels


@njit(cache=True, fastmath=False, nogil=True)
def _enumerate_rows(column_bits, logical_words, target, hard, channel_weights, order, m, original_rows):
    n, blocks = column_bits.shape
    coeff_blocks = (m+63)//64
    columns,is_basis,representations,coefficients,logical,labels = _basis_rows(column_bits,logical_words,target,hard,order,m,original_rows)
    rank = len(columns)
    expression = np.empty(coeff_blocks,np.uint64)
    signed = np.empty(n, np.float64)
    for c in range(n):
        signed[c] = -channel_weights[c] if hard[c] else channel_weights[c]
    bw = np.empty(rank, np.float64)
    for j in range(rank):
        bw[j] = signed[columns[j]]
    class_index = Dict.empty(key_type=types.uint64, value_type=types.int64)
    clabel = np.empty(n+1, np.uint64)
    ccost = np.empty(n+1, np.float64)
    cenum = np.empty(n+1, np.int64)
    cnonbasis = np.empty(n+1, np.int64)
    clabel[0] = logical
    ccost[0] = _delta(coefficients, bw, rank)
    cenum[0], cnonbasis[0] = 0, -1
    class_index[logical] = 0
    nclasses, count = 1, 0
    for raw in order:
        c = int(raw)
        if is_basis[c]:
            continue
        count += 1
        for j in range(coeff_blocks):
            expression[j] = coefficients[j] ^ representations[c, j]
        label = logical ^ labels[c] ^ logical_words[c]
        cost = signed[c] + _delta(expression, bw, rank)
        if label not in class_index:
            k = nclasses
            class_index[label] = k
            clabel[k], ccost[k], cenum[k], cnonbasis[k] = label, cost, count, c
            nclasses += 1
        else:
            k = class_index[label]
            if cost < ccost[k]:
                ccost[k], cenum[k], cnonbasis[k] = cost, count, c
    return columns[:rank], representations, coefficients, clabel[:nclasses], ccost[:nclasses], cenum[:nclasses], cnonbasis[:nclasses], count


def bound_guard(channel_weights, retain_classes=8):
    """Return a conservative roundoff allowance, or None for exact fallback."""
    weights = np.asarray(channel_weights, np.float64)
    if retain_classes != 8 or weights.ndim != 1 or len(weights) < 1:
        return None
    if not np.isfinite(weights).all() or not (weights > 0).all():
        return None
    neps = len(weights)*np.finfo(np.float64).eps
    if neps >= .25:
        return None
    total = float(np.sum(weights, dtype=np.float64))
    if not np.isfinite(total) or total > np.finfo(np.float64).max/64:
        return None
    guard = 32*(neps/(1-neps))*(total+1.0)
    if not np.isfinite(guard) or guard <= 0:
        return None
    return guard

@njit(cache=True, fastmath=False, nogil=True)
def _enumerate_bounded(column_bits, logical_words, target, hard, channel_weights, order, m, guard):
    n, blocks = column_bits.shape
    coeff_blocks = (m+63)//64
    columns,is_basis,representations,coefficients,logical,labels = _basis_rows(column_bits,logical_words,target,hard,order,m,np.empty((0,0),np.uint64))
    rank = len(columns)
    expression = np.empty(coeff_blocks,np.uint64)
    signed = np.empty(n, np.float64)
    for c in range(n):
        signed[c] = -channel_weights[c] if hard[c] else channel_weights[c]
    bw = np.empty(rank, np.float64)
    for j in range(rank):
        bw[j] = signed[columns[j]]
    class_index = Dict.empty(key_type=types.uint64, value_type=types.int64)
    clabel = np.empty(n+1, np.uint64)
    ccost = np.empty(n+1, np.float64)
    cenum = np.empty(n+1, np.int64)
    cnonbasis = np.empty(n+1, np.int64)
    clabel[0] = logical
    ccost[0] = _delta(coefficients, bw, rank)
    cenum[0], cnonbasis[0] = 0, -1
    class_index[logical] = 0
    nclasses, count = 1, 0
    # Hard-word cost and exact physical Hamming-count representation. The
    # positive-channel eligibility/FP guard is checked before this kernel.
    hard_total_cost = 0.0
    min_weight = np.inf
    hard_nonbasis_count = 0
    hard_basis_mask = np.zeros(coeff_blocks, np.uint64)
    for c in range(n):
        min_weight = min(min_weight, channel_weights[c])
        if hard[c]:
            hard_total_cost += channel_weights[c]
            if not is_basis[c]:
                hard_nonbasis_count += 1
    for j in range(rank):
        if hard[columns[j]]:
            hard_basis_mask[j//64] |= np.uint64(1) << np.uint64(j%64)
    # Keep an unsorted exact best-eight distinct-class set. Its maximum cost
    # is nonincreasing once full. The enum tie rule is needed for replacement.
    top = np.empty(8, np.int64)
    top[0] = 0
    ntop = 1
    worst = 0
    pruned, evaluated = 0, 1
    min_pruned_clearance = np.inf
    for raw in order:
        c = int(raw)
        if is_basis[c]:
            continue
        count += 1
        for j in range(coeff_blocks):
            expression[j] = coefficients[j] ^ representations[c, j]
        label = logical ^ labels[c] ^ logical_words[c]
        # Register EVERY original label in the same encounter order, even
        # when its expensive cost cannot affect the retained eight classes.
        if label not in class_index:
            k = nclasses
            class_index[label] = k
            clabel[k], ccost[k], cenum[k], cnonbasis[k] = label, np.inf, count, c
            nclasses += 1
        else:
            k = class_index[label]
        full_count = hard_nonbasis_count + (1-2*int(hard[c]))
        for j in range(coeff_blocks):
            full_count += int(_popcount(expression[j] ^ hard_basis_mask[j]))
        lower_delta = min_weight * full_count - hard_total_cost
        if ntop == 8 and lower_delta > ccost[top[worst]] + guard:
            pruned += 1
            min_pruned_clearance = min(min_pruned_clearance, lower_delta-ccost[top[worst]]-guard)
            continue
        cost = signed[c] + _delta(expression, bw, rank)
        evaluated += 1
        if cost < ccost[k]:
            ccost[k], cenum[k], cnonbasis[k] = cost, count, c
            found = False
            for j in range(ntop):
                if top[j] == k:
                    found = True
                    break
            if not found:
                if ntop < 8:
                    top[ntop] = k
                    ntop += 1
                elif cost < ccost[top[worst]] or (cost == ccost[top[worst]] and count < cenum[top[worst]]):
                    top[worst] = k
            worst = 0
            for j in range(1, ntop):
                a, b = top[j], top[worst]
                if ccost[a] > ccost[b] or (ccost[a] == ccost[b] and cenum[a] > cenum[b]):
                    worst = j

    return columns[:rank], representations, coefficients, clabel[:nclasses], ccost[:nclasses], cenum[:nclasses], cnonbasis[:nclasses], count, pruned, evaluated, min_pruned_clearance


@njit(cache=True, fastmath=False, nogil=True)
def _reconstruct(columns, representations, coefficients, nonbasis, selected, hard):
    result = np.empty((len(selected), len(hard)), np.uint8)
    for row in range(len(selected)):
        j = selected[row]
        result[row] = hard
        c = nonbasis[j]
        for block in range(len(coefficients)):
            value = coefficients[block]
            if c >= 0:
                value ^= representations[c, block]
            while value:
                bit = int(trailing_zeros(value))
                result[row, columns[block*64+bit]] ^= np.uint8(1)
                value &= value-np.uint64(1)
        if c >= 0:
            result[row, c] ^= np.uint8(1)
    return result


_column_cache = None


def _columns(words, logical_words, m):
    global _column_cache
    detector_snapshot, logical_snapshot = tuple(words), tuple(logical_words)
    if len(detector_snapshot) != len(logical_snapshot):
        raise ValueError("Detector and logical matrices must have the same column count")
    entry = _column_cache
    if entry is not None and entry[0] == m:
        detectors, logicals = entry[1:3]
        if ((detectors is detector_snapshot or detectors == detector_snapshot)
                and (logicals is logical_snapshot or logicals == logical_snapshot)):
            return entry[3], entry[4]
    nbytes = ((m + 63)//64)*8
    bits = np.empty((len(detector_snapshot), nbytes//8), np.uint64)
    for i, word in enumerate(detector_snapshot):
        if word < 0 or int(word).bit_length() > m:
            raise ValueError("Invalid detector column word")
        bits[i] = np.frombuffer(int(word).to_bytes(nbytes,"little"), dtype="<u8")
    if any(int(word)<0 or int(word).bit_length()>64 for word in logical_snapshot):
        raise ValueError("At most64 logical output bits are supported")
    logical = np.array(logical_snapshot,np.uint64,copy=True)
    bits.flags.writeable = False
    logical.flags.writeable = False
    _column_cache = (m, detector_snapshot, logical_snapshot, bits, logical)
    return bits, logical


def invalidate_cache(words=None, logical_words=None):
    """Release the matching prepared columns, or clear the cache."""
    global _column_cache
    entry = _column_cache
    if (entry is not None and (words is None or tuple(words) == entry[1])
            and (logical_words is None or tuple(logical_words) == entry[2])):
        _column_cache = None
        return 1
    return 0


def repair_channel_list(words, logical_words, syndrome, posterior, channel_weights, retain_classes=8):
    reliability = np.abs(np.asarray(posterior,np.float64))
    hard = np.asarray(posterior)<0
    channel_weights = np.asarray(channel_weights,np.float64)
    if reliability.shape != (len(words),) or channel_weights.shape != reliability.shape or not np.isfinite(reliability).all():
        raise ValueError("Invalid posterior/channel shape or finite reliability")
    syndrome = np.asarray(syndrome,np.uint8)
    m = len(syndrome)
    if m<1 or not np.isin(syndrome,[0,1]).all():
        raise ValueError("Invalid syndrome")
    bits, logical = _columns(words,logical_words,m)
    target = np.zeros(bits.shape[1],np.uint64)
    packed = np.packbits(syndrome,bitorder="little").tobytes()
    target[:] = np.frombuffer(packed + bytes(target.nbytes-len(packed)),dtype="<u8")
    order = np.argsort(reliability,kind="stable").astype(np.int64)
    guard = bound_guard(channel_weights, retain_classes)
    if guard is None:
        raw = _enumerate(bits,logical,target,hard,channel_weights,order,m)
    else:
        raw = _enumerate_bounded(bits,logical,target,hard,channel_weights,order,m,guard)[:8]
    columns, reps, coefficients, labels, costs, indices, nonbasis, count = raw
    # Each per-class minimum retains a distinct enumeration index. Thus
    # Use the enumeration index to break equal finite costs.
    # Sort nonfinite weights separately.
    if guard is not None or np.isfinite(costs).all():
        selected = np.lexsort((indices, costs))[:retain_classes]
    else:
        selected = np.asarray(sorted(range(len(labels)),key=lambda j:(costs[j],indices[j]))[:retain_classes],np.int64)
    reconstructed = _reconstruct(columns,reps,coefficients,nonbasis,selected,hard)
    supports=[]
    for row,j in enumerate(selected):
        supports.append((f"original_channel_OSD1_class_{int(labels[j])}_list_{int(indices[j])}",np.flatnonzero(reconstructed[row])))
    return supports,dict(basis_size=len(columns),order1_candidates=int(count),distinct_logical_classes=len(labels),retained_classes=len(selected),
        metric="Original channel cost of full physical word; posterior only orders basis",posterior_max_abs=float(reliability.max()))


def warm():
    words=[1,2,3];logical=[1,2,3]
    return repair_channel_list(words,logical,np.array([1,0],np.uint8),np.ones(3),np.ones(3))
