; CALIB.COM: the calibration screen for screend, the DOS screen reader (layout version 1).
;
; Usage: CALIB [seconds]
;        Shows all 256 characters and the 16 colours until a key is pressed or, with a number (1-3600), until that
;        many seconds have passed. screend learns this host's font and colours from it, through the HDMI capture.
;        Run it again after changing the host, its video card or the VGA-to-HDMI adapter.
; Build: nasm -f bin -o CALIB.COM CALIB.ASM
;
; The layout is defined cell by cell in src/screend/calib_layout.py. tests/test_calib.py runs this program under
; MS-DOS 6.22 in QEMU and compares text memory with that definition, so change both together (and the version).
;
; It writes the characters straight into text memory at B800:0000. That's the only way to show the glyphs of
; 00h-1Fh, which DOS would act on as control codes. It NEVER sets a video mode: it refuses unless the screen is
; already the 80x25 colour text mode (mode 3, page 0, 25 rows), so the display timing stays exactly what the
; capture chain uses. The cursor is hidden while the pattern is up, since a blinking cursor would spoil the glyph under it.
; On exit the previous screen contents, cursor shape and cursor position are put back.
;
; Exit code: 0 closed by a key, 1 closed after the given seconds, 2 refused (usage, or not the 80x25 text mode).

bits 16
cpu 386
org 0x100

VSEG            equ 0xB800
COLS            equ 80
ROWS            equ 25
A_NORM          equ 0x07
A_BRIGHT        equ 0x0F
HDR_ROW         equ 1
GRID_ROW        equ 2
GRID_COL        equ 8
LABEL_COL       equ 4
FG_SWATCH_COL   equ 58
FG_TEXT_COL     equ 63
BG_SWATCH_COL   equ 68
BG_TEXT_COL     equ 73
SAMPLE_COL      equ 2
EXIT_ROW        equ 23
MAX_SECONDS     equ 3600            ; 3600 s = 65520 ticks: still fits the 16-bit tick difference

start:
        cld
; ---- command line: nothing, a number of seconds, or anything else (usage) ----------------------------------------
        mov si, 0x81
        xor bx, bx                  ; bx = seconds
.skip:  lodsb
        cmp al, ' '
        je .skip
        cmp al, 9
        je .skip
        cmp al, 13
        je args_done
.num:   cmp al, '0'
        jb usage
        cmp al, '9'
        ja usage
        sub al, '0'
        cbw
        xchg ax, bx                 ; ax = value so far, bx = digit
        mov dx, 10
        mul dx                      ; at most 3600*10: no overflow
        add ax, bx
        xchg ax, bx                 ; bx = new value
        cmp bx, MAX_SECONDS
        ja usage
        lodsb
        cmp al, 13
        je args_done
        cmp al, ' '
        je .trail
        cmp al, 9
        jne .num
.trail: lodsb
        cmp al, ' '
        je .trail
        cmp al, 9
        je .trail
        cmp al, 13
        jne usage
args_done:
        mov [seconds], bx

; ---- refuse anything but 80x25 colour text on page 0. Never set a mode. ------------------------------------------
        mov ah, 0x0F
        int 0x10                    ; al = mode, ah = columns, bh = page
        cmp al, 3
        jne bad_mode
        cmp ah, COLS
        jne bad_mode
        test bh, bh
        jnz bad_mode
        push ds
        push word 0x40
        pop ds
        mov al, [0x84]              ; BIOS data: rows - 1 (EGA and later)
        pop ds
        cmp al, ROWS - 1
        jne bad_mode

; ---- save the screen and the cursor, hide the cursor -------------------------------------------------------------
        push ds
        push ds
        pop es                      ; es = our segment
        push word VSEG
        pop ds
        xor si, si
        mov di, saved
        mov cx, COLS * ROWS
        rep movsw
        pop ds
        mov ah, 3
        xor bh, bh
        int 0x10
        mov [cur_shape], cx
        mov [cur_pos], dx
        mov ah, 1
        mov cx, 0x2000              ; cursor off
        int 0x10

; ---- draw ---------------------------------------------------------------------------------------------------------
        push word VSEG
        pop es
        xor di, di
        mov ax, (A_NORM << 8) | ' '
        mov cx, COLS * ROWS
        rep stosw

        mov ax, (A_BRIGHT << 8) | 0xDB  ; alignment marks in the four corners
        mov [es:0], ax
        mov [es:(COLS - 1) * 2], ax
        mov [es:(ROWS - 1) * COLS * 2], ax
        mov [es:((ROWS - 1) * COLS + COLS - 1) * 2], ax

        mov dx, (0 << 8) | 2
        mov ah, A_NORM
        mov si, s_title
        call put_str

        xor bx, bx                  ; column header: hex digit of the low nibble
hdr_loop:
        mov al, bl
        mov cl, 3
        mul cl
        add al, GRID_COL
        mov dl, al
        mov dh, HDR_ROW
        call cell_addr
        mov al, [hexdig + bx]
        mov ah, A_NORM
        stosw
        inc bx
        cmp bx, 16
        jb hdr_loop

        xor bx, bx                  ; the 256 characters, code hi*16+lo at row 2+hi, col 8+3*lo
grid_loop:
        mov dh, bl
        shr dh, 4
        add dh, GRID_ROW
        mov al, bl
        and al, 0x0F
        mov cl, 3
        mul cl
        add al, GRID_COL
        mov dl, al
        call cell_addr
        mov al, bl
        mov ah, A_NORM
        stosw
        test bl, 0x0F               ; row label at the start of each row
        jnz .next
        mov dl, LABEL_COL
        call cell_addr
        push bx
        shr bx, 4
        mov al, [hexdig + bx]
        pop bx
        mov ah, A_NORM
        stosw
.next:  inc bx
        cmp bx, 256
        jb grid_loop

        xor bx, bx                  ; colours: foreground i in every row, background i in rows 2-9
colour_loop:
        mov dh, bl
        add dh, GRID_ROW
        mov dl, FG_SWATCH_COL
        mov al, 0xDB
        mov ah, bl
        mov cx, 4
        call put_n
        mov dl, FG_TEXT_COL
        mov ah, bl
        mov si, s_sample3
        call put_str
        cmp bl, 8
        jae .nobg
        mov dl, BG_SWATCH_COL
        mov al, ' '
        mov ah, bl
        shl ah, 4
        or ah, A_NORM
        mov cx, 4
        call put_n
        mov dl, BG_TEXT_COL
        mov ah, bl
        shl ah, 4
        or ah, A_BRIGHT
        mov si, s_sample3
        call put_str
.nobg:  inc bx
        cmp bx, 16
        jb colour_loop

        mov dx, (19 << 8) | SAMPLE_COL  ; sample text: inverse, bright, white on blue
        mov ah, 0x70
        mov si, s_sample
        call put_str
        mov dx, (20 << 8) | SAMPLE_COL
        mov ah, 0x0F
        mov si, s_sample
        call put_str
        mov dx, (21 << 8) | SAMPLE_COL
        mov ah, 0x1F
        mov si, s_sample
        call put_str
        mov dx, (EXIT_ROW << 8) | 2
        mov ah, A_NORM
        mov si, s_exit
        call put_str

; ---- wait for a key, or for the given seconds (18.2 BIOS ticks a second) --------------------------------------
        mov ax, [seconds]
        mov dx, 182
        mul dx
        mov cx, 10
        div cx                      ; ax = ticks, at most 65520
        mov [limit], ax
        call get_tick
        mov [t0], ax
wait_loop:
        mov ah, 1
        int 0x16                    ; key waiting?
        jnz got_key
        cmp word [seconds], 0
        je .idle
        call get_tick
        sub ax, [t0]                ; 16-bit difference: right across midnight and the low-word wrap
        cmp ax, [limit]
        jae timed_out
.idle:  sti
        hlt                         ; until the next timer or keyboard interrupt
        jmp wait_loop
got_key:
        xor ah, ah
        int 0x16                    ; take the key
        mov byte [exitcode], 0
        jmp restore
timed_out:
        mov byte [exitcode], 1

; ---- put the screen and the cursor back -------------------------------------------------------------------------
restore:
        push word VSEG
        pop es
        xor di, di
        mov si, saved
        mov cx, COLS * ROWS
        rep movsw
        mov ah, 1
        mov cx, [cur_shape]
        int 0x10
        mov ah, 2
        xor bh, bh
        mov dx, [cur_pos]
        int 0x10
        mov al, [exitcode]
        mov ah, 0x4C
        int 0x21

usage:
        mov dx, s_usage
        jmp refuse
bad_mode:
        mov dx, s_badmode
refuse:
        mov ah, 9
        int 0x21
        mov ax, 0x4C02
        int 0x21

; ---- helpers ----------------------------------------------------------------------------------------------------
cell_addr:                          ; dh = row, dl = col -> di = offset in text memory. Keeps every other register.
        push ax
        mov al, dh
        mov ah, COLS
        mul ah
        add al, dl
        adc ah, 0
        shl ax, 1
        mov di, ax
        pop ax
        ret

put_str:                            ; ds:si = zero-terminated text, ah = attribute, at dh = row, dl = col
        call cell_addr
.l:     lodsb
        test al, al
        jz .d
        stosw
        jmp .l
.d:     ret

put_n:                              ; cx copies of al with attribute ah, at dh = row, dl = col
        call cell_addr
        rep stosw
        ret

get_tick:                           ; ax = low word of the BIOS tick count
        push ds
        push word 0x40
        pop ds
        mov ax, [0x6C]
        pop ds
        ret

; ---- data ---------------------------------------------------------------------------------------------------------
s_title     db "SCREEND CALIBRATION 1", 0
s_sample3   db "Aa8", 0
s_sample    db "0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdefghijklmnopqrstuvwxyz", 0
s_exit      db "PRESS ANY KEY TO EXIT", 0
hexdig      db "0123456789ABCDEF"
s_usage     db "CALIB [seconds]: the calibration screen for screend (layout 1).", 13, 10
            db "Shows all 256 characters and the 16 colours until a key is pressed, or for the", 13, 10
            db "given number of seconds (1-3600). Exit code 0 key, 1 time up, 2 refused.", 13, 10, "$"
s_badmode   db "CALIB: needs the 80x25 colour text screen (mode 3, page 0). Nothing was changed.", 13, 10, "$"
exitcode    db 0

section .bss
seconds     resw 1
limit       resw 1
t0          resw 1
cur_shape   resw 1
cur_pos     resw 1
saved       resw COLS * ROWS
