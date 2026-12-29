#!/usr/bin/env python3
"""gguf_types.py — list the quant formats inside a GGUF (header parse only)."""
import struct
import collections
import sys

TYPES = {
    0:'F32',1:'F16',2:'Q4_0',3:'Q4_1',6:'Q5_0',7:'Q5_1',8:'Q8_0',9:'Q8_1',
    10:'Q2_K',11:'Q3_K',12:'Q4_K',13:'Q5_K',14:'Q6_K',15:'Q8_K',
    16:'IQ2_XXS',17:'IQ2_XS',18:'IQ3_XXS',19:'IQ1_S',20:'IQ4_NL',21:'IQ3_S',22:'IQ2_S',
    23:'IQ4_XS',24:'I8',25:'I16',26:'I32',27:'I64',28:'F64',29:'IQ1_M',30:'BF16',
    31:'Q4_0_4_4',32:'Q4_0_4_8',33:'Q4_0_8_8',34:'Q4_0_8_4',35:'Q4_1_4_4',36:'Q4_1_4_8',
    37:'Q4_1_8_8',38:'Q4_1_8_4',39:'Q5_0_4_4',40:'Q5_0_4_8',41:'Q5_0_8_8',42:'Q5_0_8_4',
    43:'Q5_1_4_4',44:'Q5_1_4_8',45:'Q5_1_8_8',46:'Q5_1_8_4',47:'IQ2_XXS_4_4',48:'IQ2_XXS_4_8',
    49:'IQ2_XXS_8_8',50:'IQ2_XXS_8_4',51:'IQ2_XS_4_4',52:'IQ2_XS_4_8',53:'IQ2_XS_8_8',
    54:'IQ2_XS_8_4',55:'IQ3_XXS_4_4',56:'IQ3_XXS_4_8',57:'IQ3_XXS_8_8',58:'IQ3_XXS_8_4',
    59:'IQ1_S_4_4',60:'IQ1_S_4_8',61:'IQ1_S_8_8',62:'IQ1_S_8_4',63:'IQ4_NL_4_4',64:'IQ4_NL_4_8',
    65:'IQ4_NL_8_8',66:'IQ4_NL_8_4',67:'IQ3_S_4_4',68:'IQ3_S_4_8',69:'IQ3_S_8_8',70:'IQ3_S_8_4',
    71:'IQ2_S_4_4',72:'IQ2_S_4_8',73:'IQ2_S_8_8',74:'IQ2_S_8_4',75:'IQ4_XS_4_4',76:'IQ4_XS_4_8',
    77:'IQ4_XS_8_8',78:'IQ4_XS_8_4',79:'I8_4_4',80:'I8_4_8',81:'I8_8_8',82:'I8_8_4',
    83:'I16_4_4',84:'I16_4_8',85:'I16_8_8',86:'I16_8_4',87:'I32_4_4',88:'I32_4_8',
    89:'I32_8_8',90:'I32_8_4',91:'I64_4_4',92:'I64_4_8',93:'I64_8_8',94:'I64_8_4',
    95:'F64_4_4',96:'F64_4_8',97:'F64_8_8',98:'F64_8_4',99:'IQ1_M_4_4',100:'IQ1_M_4_8',
    101:'IQ1_M_8_8',102:'IQ1_M_8_4',103:'BF16_4_4',104:'BF16_4_8',105:'BF16_8_8',106:'BF16_8_4',
    107:'Q4_K_4_4',108:'Q4_K_4_8',109:'Q4_K_8_8',110:'Q4_K_8_4',111:'Q5_K_4_4',112:'Q5_K_4_8',
    113:'Q5_K_8_8',114:'Q5_K_8_4',115:'Q6_K_4_4',116:'Q6_K_4_8',117:'Q6_K_8_8',118:'Q6_K_8_4',
    119:'IQ2_K',120:'IQ2_K_4_4',121:'IQ2_K_4_8',122:'IQ2_K_8_8',123:'IQ2_K_8_4',
    124:'IQ3_K',125:'IQ3_K_4_4',126:'IQ3_K_4_8',127:'IQ3_K_8_8',128:'IQ3_K_8_4',
    129:'IQ4_K',130:'IQ4_K_4_4',131:'IQ4_K_4_8',132:'IQ4_K_8_8',133:'IQ4_K_8_4',
    134:'IQ5_K',135:'IQ5_K_4_4',136:'IQ5_K_4_8',137:'IQ5_K_8_8',138:'IQ5_K_8_4',
    139:'IQ6_K',140:'IQ6_K_4_4',141:'IQ6_K_4_8',142:'IQ6_K_8_8',143:'IQ6_K_8_4',
    144:'MQ4_0',145:'MQ4_1',146:'MQ5_0',147:'MQ5_1',148:'MQ8_0',
    149:'Q4_0_R8',150:'Q4_1_R8',151:'Q5_0_R8',152:'Q5_1_R8',153:'Q8_0_R8',
    154:'Q2_K_R8',155:'Q3_K_R8',156:'Q4_K_R8',157:'Q5_K_R8',158:'Q6_K_R8',
    159:'MXFP4',160:'MXFP4_R8',161:'Q8_K_R8',162:'IQ2_XXS_R8',163:'IQ2_XS_R8',
}

# GGUF metadata value types -> byte size (for arrays)
META_SIZES = {0:1, 1:1, 2:2, 3:2, 4:4, 5:4, 6:4, 7:1, 10:8, 11:8, 12:8}


def read_gguf(path, want_meta=False):
    meta = {}
    with open(path, 'rb') as f:
        magic = f.read(4)
        assert magic == b'GGUF', magic
        version, n_tensors, n_kv = struct.unpack('<IQQ', f.read(20))

        def read_val(vtype):
            if vtype in (0, 1, 7):
                return struct.unpack('<B', f.read(1))[0]
            if vtype in (2, 3):
                return struct.unpack('<H', f.read(2))[0]
            if vtype in (4, 5, 6):
                return struct.unpack('<I', f.read(4))[0]
            if vtype in (10, 11, 12):
                return struct.unpack('<Q', f.read(8))[0]
            if vtype == 8:
                slen = struct.unpack('<Q', f.read(8))[0]
                return f.read(slen).decode('utf-8', 'replace')
            if vtype == 9:
                etype, alen = struct.unpack('<IQ', f.read(12))
                if etype == 8:
                    return [read_val(8) for _ in range(alen)]
                size = META_SIZES.get(etype)
                if size is None:
                    raise ValueError(f'array etype {etype}')
                f.read(size * alen)
                return f'<array {alen} x type {etype}>'
            raise ValueError(f'vtype {vtype}')

        for _ in range(n_kv):
            klen = struct.unpack('<Q', f.read(8))[0]
            key = f.read(klen).decode('utf-8', 'replace')
            vtype = struct.unpack('<I', f.read(4))[0]
            val = read_val(vtype)
            if want_meta:
                meta[key] = val

        types = collections.Counter()
        names_by_type = collections.defaultdict(list)
        for _ in range(n_tensors):
            nlen = struct.unpack('<Q', f.read(8))[0]
            name = f.read(nlen).decode('utf-8', 'replace')
            ndims = struct.unpack('<I', f.read(4))[0]
            f.read(8 * ndims)
            ttype = struct.unpack('<I', f.read(4))[0]
            f.read(8)
            tname = TYPES.get(ttype, f'UNKNOWN({ttype})')
            types[tname] += 1
            if len(names_by_type[tname]) < 4:
                names_by_type[tname].append(name)
    return version, n_tensors, types, names_by_type, meta


if __name__ == '__main__':
    for path in sys.argv[1:]:
        v, n, types, names, meta = read_gguf(path, want_meta=True)
        print(f'== {path}')
        print(f'   gguf v{v}, {n} tensors')
        for k in ('general.architecture', 'general.name', 'llama.block_count',
                  'llama.embedding_length', 'llama.context_length',
                  'tokenizer.ggml.model'):
            if k in meta:
                print(f'   {k} = {meta[k]}')
        for t, c in types.most_common():
            print(f'   {t:16s} {c:5d}  e.g. {names[t][:2]}')
